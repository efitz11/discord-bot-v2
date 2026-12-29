import io
import json
import math
import asyncio
import os
import re
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
import aiohttp
import discord
from discord import app_commands
from discord.ext import commands
from PIL import Image, ImageDraw

from core.visualizer import generate_price_chart, generate_index_chart, generate_market_chart, _dv
from core.utils import ET_ZONE
from core.views import OptionView, ExpiringView


RADAR_ZOOM_LEVELS = (7, 8, 9)  # map zooms for the "Zoom level 1/2/3" buttons, wide → close
RADAR_DEFAULT_ZOOM = 9
RADAR_ANIM_FRAMES = 12        # past frames in the animated GIF (10 min apart → ~2 hours)
RADAR_ANIM_FRAME_MS = 250     # per-frame delay
RADAR_ANIM_HOLD_MS = 1500     # pause on the newest frame before looping
TILE_SIZE = 256
OUTPUT_SIZE = 768  # final image size
# Radar sources in priority order; both speak the RainViewer v2 API.
# LibreWXR serves up to zoom 12 with The Weather Channel colors (scheme 4) + snow colors;
# RainViewer's free tier caps at zoom 7, one color scheme and no snow, so it's only a fallback.
RADAR_SOURCES = (
    {"name": "LibreWXR", "meta": "https://api.librewxr.net/public/weather-maps.json",
     "max_zoom": 12, "style": "4/1_1", "legend": True, "skip_palette_tiles": False},
    {"name": "RainViewer", "meta": "https://api.rainviewer.com/public/weather-maps.json",
     "max_zoom": 7, "style": "2/1_1", "legend": False, "skip_palette_tiles": True},
)
# Legend swatches: The Weather Channel scheme at 10–65 dBZ in 5 dBZ steps (LibreWXR color_table.csv)
LEGEND_RAIN = ("#01b714", "#088915", "#11651a", "#064307", "#ffee07", "#f8bb08",
               "#f38b08", "#f07108", "#ea5e09", "#df370a", "#d3100c", "#c00d09")
LEGEND_SNOW = ("#8fffff", "#7fefff", "#6fdfff", "#5fcfff", "#4fafff", "#3f9fff",
               "#2f8fff", "#1f7fff", "#0f6fff", "#005fff", "#004fff", "#003fff")
RADAR_DEFAULT_LAT_LON = (38.8730, -77.0074)  # Nationals Park, Washington DC
SNOW_DEFAULT_OFFICE = "lwx"   # NWS Baltimore/Washington


def snow_map_url(office: str) -> str:
    """The storm total snow forecast image an NWS forecast office posts during winter events."""
    return f"https://www.weather.gov/images/{office}/winter/StormTotalSnow.jpg"


def short_place_name(display_name: str) -> str:
    """Nominatim's "Malone, Franklin County, New York, United States" -> "Malone, New York"."""
    parts = [p.strip() for p in display_name.split(",") if p.strip()]
    if parts and parts[-1] == "United States":
        parts = parts[:-1]
    if parts and parts[-1].replace("-", "").isdigit():   # trailing zip code
        parts = parts[:-1]
    return ", ".join([parts[0], parts[-1]]) if len(parts) > 1 else (parts[0] if parts else display_name)
RADAR_OPACITY = 1.0  # 0–1; roads/labels are drawn on top, so radar can be fully opaque
# Esri layers: unlabeled base under the radar, transparent roads + place names over it (note {y}/{x} order)
_ESRI = "https://server.arcgisonline.com/ArcGIS/rest/services"
BASE_TILE_URL = _ESRI + "/Canvas/World_Light_Gray_Base/MapServer/tile/{z}/{y}/{x}"
ROADS_TILE_URL = _ESRI + "/Reference/World_Transportation/MapServer/tile/{z}/{y}/{x}"
LABELS_TILE_URL = _ESRI + "/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}"
GRID = 5  # fetch 5×5 tiles then crop to center on the exact query point


def _draw_location_marker(img: Image.Image, x: int, y: int) -> None:
    """Black/white target at (x, y), visible over any radar color."""
    draw = ImageDraw.Draw(img)
    for r, color in ((6, "black"), (5, "white"), (3, "black")):
        draw.ellipse((x - r, y - r, x + r, y + r), fill=color)


def _draw_frame_time(img: Image.Image, epoch_secs: int) -> Image.Image:
    """Frame timestamp (Eastern) in the top-left corner of an animation frame."""
    text = datetime.fromtimestamp(epoch_secs, ET_ZONE).strftime("%-I:%M %p ET")
    font = _dv("DejaVuSans-Bold.ttf", 14)
    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    x0, y0, x1, y1 = draw.textbbox((18, 18), text, font=font)
    draw.rounded_rectangle((x0 - 8, y0 - 6, x1 + 8, y1 + 6), radius=6, fill=(255, 255, 255, 215))
    draw.text((18, 18), text, font=font, fill="black")
    return Image.alpha_composite(img, layer)


def _save_gif(buf: io.BytesIO, frames: list[Image.Image]) -> None:
    """Write RGB frames as a looping GIF sharing one palette (smaller file, no color flicker)."""
    thumb = 192
    montage = Image.new('RGB', (thumb * len(frames), thumb))
    for i, f in enumerate(frames):
        montage.paste(f.resize((thumb, thumb), Image.Resampling.NEAREST), (i * thumb, 0))
    palette = montage.quantize(colors=256, method=Image.Quantize.MEDIANCUT)
    pframes = [f.quantize(palette=palette, dither=Image.Dither.NONE) for f in frames]
    durations = [RADAR_ANIM_FRAME_MS] * (len(pframes) - 1) + [RADAR_ANIM_HOLD_MS]
    pframes[0].save(buf, format='GIF', save_all=True, append_images=pframes[1:],
                    duration=durations, loop=0)


class RadarView(ExpiringView):
    """Zoom level 1/2/3 buttons plus an Animate toggle; the active choices are highlighted.
    render(zoom, animate) returns (embed, file) or an error string."""
    def __init__(self, render, timeout: float = 600):
        super().__init__(timeout=timeout)
        self.render = render
        self.zoom, self.animate = RADAR_DEFAULT_ZOOM, False
        self._layout()

    def _layout(self):
        self.clear_items()
        for i, z in enumerate(RADAR_ZOOM_LEVELS, start=1):
            btn = discord.ui.Button(
                label=f"Zoom level {i}",
                style=discord.ButtonStyle.primary if z == self.zoom else discord.ButtonStyle.secondary,
            )
            btn.callback = lambda interaction, z=z: self._select(interaction, z, self.animate)
            self.add_item(btn)
        anim = discord.ui.Button(
            label="▶ Animate",
            style=discord.ButtonStyle.primary if self.animate else discord.ButtonStyle.secondary,
        )
        anim.callback = lambda interaction: self._select(interaction, self.zoom, not self.animate)
        self.add_item(anim)

    async def _select(self, interaction: discord.Interaction, zoom: int, animate: bool):
        await interaction.response.defer()
        if (zoom, animate) == (self.zoom, self.animate):
            return
        result = await self.render(zoom, animate)
        if isinstance(result, str):
            await interaction.followup.send(result, ephemeral=True)
            return
        embed, file = result
        self.zoom, self.animate = zoom, animate
        self._layout()
        await self._rerender(interaction, embed, file)


def _draw_radar_legend(img: Image.Image) -> Image.Image:
    """Rain/snow intensity key in the bottom-left corner."""
    font = _dv("DejaVuSans-Bold.ttf", 12)
    small = _dv("DejaVuSans.ttf", 11)
    swatch_w, swatch_h, label_w, pad, gap = 12, 10, 40, 8, 5
    bar_w = swatch_w * len(LEGEND_RAIN)
    panel_w = pad * 2 + label_w + bar_w
    panel_h = pad * 2 + swatch_h * 2 + gap + 14
    x0, y0 = 10, img.height - panel_h - 10

    layer = Image.new('RGBA', img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    draw.rounded_rectangle((x0, y0, x0 + panel_w, y0 + panel_h), radius=6, fill=(255, 255, 255, 215))
    for row, (label, colors) in enumerate((("Rain", LEGEND_RAIN), ("Snow", LEGEND_SNOW))):
        ry = y0 + pad + row * (swatch_h + gap)
        draw.text((x0 + pad, ry + swatch_h / 2), label, font=font, fill="black", anchor="lm")
        for i, color in enumerate(colors):
            sx = x0 + pad + label_w + i * swatch_w
            draw.rectangle((sx, ry, sx + swatch_w - 1, ry + swatch_h - 1), fill=color)
    ty = y0 + pad + 2 * swatch_h + gap + 2
    draw.text((x0 + pad + label_w, ty), "Light", font=small, fill="#333333", anchor="lt")
    draw.text((x0 + pad + label_w + bar_w, ty), "Heavy", font=small, fill="#333333", anchor="rt")
    return Image.alpha_composite(img, layer)


def _lat_lon_to_pixel(lat: float, lon: float, zoom: int) -> tuple[float, float]:
    """Global pixel position of (lat, lon) at the given zoom level."""
    lat_rad = math.radians(lat)
    n = 2 ** zoom
    gx = (lon + 180.0) / 360.0 * n * TILE_SIZE
    gy = (1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n * TILE_SIZE
    return gx, gy


STOCK_INDEXES = [
    ("^DJI", "Dow Jones"),
    ("^GSPC", "S&P 500"),
    ("^IXIC", "Nasdaq"),
]

# (symbol, legend label, line color) for the overlaid intraday index chart
STOCK_INDEX_CHART = [
    ("^DJI", "Dow", (94, 151, 246)),
    ("^GSPC", "S&P 500", (75, 201, 122)),
    ("^IXIC", "Nasdaq", (240, 170, 76)),
]

# Shown in place of the indexes when the US market is closed (mirrors the
# Yahoo Finance homepage, which swaps to futures outside regular hours)
STOCK_FUTURES = [
    ("YM=F", "Dow Fut"),
    ("ES=F", "S&P Fut"),
    ("NQ=F", "Nasdaq Fut"),
]

STOCK_FUTURES_CHART = [
    ("YM=F", "Dow", (94, 151, 246)),
    ("ES=F", "S&P 500", (75, 201, 122)),
    ("NQ=F", "Nasdaq", (240, 170, 76)),
]


def _abbrev_number(n) -> str:
    """1234567890 -> '1.2B'"""
    if n is None:
        return "-"
    for div, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suffix}"
    return f"{n:,.0f}"


def _desc_to_icon(d: str) -> str:
    d = d.lower()
    if "thunder" in d:
        return "⛈️"
    elif "snow" in d or "blizzard" in d:
        return "❄️"
    elif "rain" in d or "drizzle" in d or "shower" in d:
        return "🌧️"
    elif "overcast" in d or "cloudy" in d:
        return "☁️"
    elif "partly" in d or "mist" in d or "fog" in d:
        return "⛅"
    elif "sunny" in d or "clear" in d:
        return "☀️"
    return "🌡️"


def _aqi_category(aqi: int) -> tuple[str, str]:
    """US AQI value -> (label, emoji)."""
    if aqi <= 50:
        return "Good", "🟢"
    elif aqi <= 100:
        return "Moderate", "🟡"
    elif aqi <= 150:
        return "Unhealthy for Sensitive Groups", "🟠"
    elif aqi <= 200:
        return "Unhealthy", "🔴"
    elif aqi <= 300:
        return "Very Unhealthy", "🟣"
    return "Hazardous", "🟤"


POLY_CHART_COLORS = [
    (94, 151, 246), (75, 201, 122), (240, 170, 76), (239, 68, 68),
    (168, 85, 247), (45, 212, 191), (236, 72, 153), (163, 163, 163),
]


class PolymarketEventChartSelect(discord.ui.Select):
    def __init__(self, cog, event_options: list[dict]):
        options = [
            discord.SelectOption(
                label=eo["event_title"][:100],
                description=f"{len(eo['markets'])} outcomes overlaid",
                value=str(i),
            )
            for i, eo in enumerate(event_options)
        ]
        super().__init__(placeholder="Chart a market's price history…", options=options, min_values=1, max_values=1)
        self.cog = cog
        self.event_options = event_options

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer()
        eo = self.event_options[int(self.values[0])]
        await self.cog._send_polymarket_event_chart(interaction, eo)


class PolymarketChartView(discord.ui.View):
    def __init__(self, cog, event_options: list[dict]):
        super().__init__(timeout=600)
        if event_options:
            self.add_item(PolymarketEventChartSelect(cog, event_options[:25]))


# range_key -> (CLOB prices-history interval, fidelity in minutes, chart label)
POLY_RANGES = {
    "1D":  ("1d",  5,   "Past Day"),
    "1W":  ("1w",  30,  "Past Week"),
    "1M":  ("1m",  180, "Past Month"),
    "All": ("max", 180, "Since Market Open"),
}
POLY_DEFAULT_RANGE = "All"


class ExtendedSlash(commands.Cog):

    def __init__(self, bot):
        self.bot = bot

    @staticmethod
    def _normalize_search_text(s: str) -> str:
        """Lowercase and collapse punctuation/hyphens to spaces, e.g. 'KY-06' -> 'ky 06'."""
        return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()

    async def _yahoo_crumb(self, session, force: bool = False) -> tuple[str, str] | None:
        """Yahoo quote API needs a session cookie + crumb token; cache them."""
        if not force and getattr(self, "_crumb_cache", None):
            return self._crumb_cache
        try:
            async with session.get("https://fc.yahoo.com", headers={"User-Agent": "Mozilla/5.0"}) as resp:
                cookie = resp.headers.get("Set-Cookie", "").split(";")[0]
            if not cookie:
                return None
            async with session.get(
                "https://query1.finance.yahoo.com/v1/test/getcrumb",
                headers={"User-Agent": "Mozilla/5.0", "Cookie": cookie},
            ) as resp:
                crumb = (await resp.text()).strip()
            if not crumb or "<" in crumb:
                return None
        except Exception:
            return None
        self._crumb_cache = (cookie, crumb)
        return self._crumb_cache

    async def _fetch_quotes(self, session, symbols: list[str]) -> list[dict]:
        """Fetch quotes from Yahoo Finance's v7 quote endpoint (free, no API key)."""
        for attempt in range(2):
            auth = await self._yahoo_crumb(session, force=attempt > 0)
            if not auth:
                return []
            cookie, crumb = auth
            url = (
                "https://query1.finance.yahoo.com/v7/finance/quote"
                f"?symbols={urllib.parse.quote(','.join(symbols))}&crumb={urllib.parse.quote(crumb)}"
            )
            try:
                async with session.get(url, headers={"User-Agent": "Mozilla/5.0", "Cookie": cookie}) as resp:
                    if resp.status in (401, 403):  # stale crumb — refresh and retry once
                        continue
                    if resp.status != 200:
                        return []
                    data = await resp.json(content_type=None)
                return data.get("quoteResponse", {}).get("result") or []
            except Exception:
                return []
        return []

    # range_key -> (Yahoo interval, Yahoo range)
    CHART_RANGES = {
        "1H":  ("1m",  "1d"),   # fetched as 1d/1m, then sliced to the last hour
        "1D":  ("5m",  "1d"),
        "5D":  ("15m", "5d"),
        "30D": ("60m", "1mo"),
        "6M":  ("1d",  "6mo"),
        "YTD": ("1d",  "ytd"),
        "1Y":  ("1d",  "1y"),
        "5Y":  ("1wk", "5y"),
    }

    # range_key -> readable label for the text line
    RANGE_LABELS = {
        "1H": "Past Hour", "5D": "Past 5 Days", "30D": "Past 30 Days",
        "6M": "Past 6 Months", "YTD": "Year to Date", "1Y": "Past Year", "5Y": "Past 5 Years",
    }

    async def _fetch_chart_points(self, session, symbol: str, range_key: str):
        """Fetch (points, meta) of (unix_ts, close) for a symbol/range from Yahoo,
        or (None, None) on failure."""
        interval, yrange = self.CHART_RANGES.get(range_key, self.CHART_RANGES["1D"])
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{urllib.parse.quote(symbol)}?interval={interval}&range={yrange}&includePrePost=false"
        )
        try:
            async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}) as resp:
                if resp.status != 200:
                    return None, None
                data = await resp.json(content_type=None)
            result = (data.get("chart", {}).get("result") or [None])[0]
            if not result:
                return None, None
            meta = result.get("meta", {})
            timestamps = result.get("timestamp") or []
            closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            points = [(ts, c) for ts, c in zip(timestamps, closes) if c is not None]
            return points, meta
        except Exception as e:
            print(f"[stock] chart fetch error for {symbol} ({range_key}): {e}")
            return None, None

    async def _price_chart(self, session, symbol: str, range_key: str):
        """Build a price chart for the given range.

        Returns (chart_buf, stats) where stats is {"baseline", "last"} for the
        range, or (None, None) on failure.
        """
        try:
            points, meta = await self._fetch_chart_points(session, symbol, range_key)
            if not points:
                return None, None

            # 1H: keep only the last 60 minutes of available data
            if range_key == "1H" and points:
                cutoff = points[-1][0] - 3600
                sliced = [p for p in points if p[0] >= cutoff]
                if len(sliced) >= 2:
                    points = sliced

            if len(points) < 2:
                return None, None

            # Baseline: previous close for the intraday view, else the range-start price
            if range_key in ("1D", "YTD") and meta.get("chartPreviousClose") is not None:
                baseline = meta["chartPreviousClose"]
            else:
                baseline = points[0][1]

            stats = {"baseline": baseline, "last": points[-1][1]}
            loop = asyncio.get_event_loop()
            chart = await loop.run_in_executor(
                None, generate_price_chart, points, baseline,
                meta.get("gmtoffset", 0), range_key, range_key, symbol,
            )
            return chart, stats
        except Exception as e:
            print(f"[stock] price chart error for {symbol} ({range_key}): {e}")
            return None, None

    async def _index_chart(self, session, specs, range_key: str = "1D") -> io.BytesIO | None:
        """Build a chart overlaying the given symbols, each normalized to % change
        (from the previous close for 1D/YTD, else from the start of the range) so
        they share one axis."""
        async def one(sym, label, color):
            points, meta = await self._fetch_chart_points(session, sym, range_key)
            if not points or len(points) < 2:
                return None
            if range_key == "1H":
                cutoff = points[-1][0] - 3600
                sliced = [p for p in points if p[0] >= cutoff]
                if len(sliced) >= 2:
                    points = sliced
            base = meta.get("chartPreviousClose") if range_key in ("1D", "YTD") else None
            if base is None:
                base = points[0][1]
            pct = [(ts, (p / base - 1.0) * 100.0) for ts, p in points]
            return {"label": label, "color": color, "points": pct,
                    "last": pct[-1][1], "gmt": meta.get("gmtoffset", 0)}

        results = await asyncio.gather(*(one(s, l, c) for s, l, c in specs))
        series = [r for r in results if r]
        if len(series) < 2:
            return None
        tz_off = series[0]["gmt"]
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, generate_index_chart, series, tz_off, range_key)

    async def _build_market_summary(self, session, range_key: str):
        """Major indexes during regular hours, futures when closed (mirrors the
        Yahoo Finance homepage). Returns (embed, file|None) or an error string."""
        index_quotes = await self._fetch_quotes(session, [sym for sym, _ in STOCK_INDEXES])
        by_symbol = {q.get("symbol"): q for q in index_quotes}
        market_open = any(
            (by_symbol.get(sym) or {}).get("marketState") == "REGULAR"
            for sym, _ in STOCK_INDEXES
        )

        if market_open:
            groups, chart_specs = STOCK_INDEXES, STOCK_INDEX_CHART
            quotes_by, title, chart_name = by_symbol, "📊 Market Summary", "indexes.png"
        else:
            fut_quotes = await self._fetch_quotes(session, [sym for sym, _ in STOCK_FUTURES])
            quotes_by = {q.get("symbol"): q for q in fut_quotes}
            groups, chart_specs = STOCK_FUTURES, STOCK_FUTURES_CHART
            title, chart_name = "📊 Futures", "futures.png"

        lines = []
        for sym, label in groups:
            q = quotes_by.get(sym)
            if not q or q.get("regularMarketPrice") is None:
                continue
            lines.append(
                f"{label:<11}{q['regularMarketPrice']:>12,.2f}"
                f"{q.get('regularMarketChangePercent', 0.0):>+8.2f}%"
            )
        if not lines:
            return "Could not fetch market data right now."

        embed = discord.Embed(
            title=title,
            description=f"```{chr(10).join(lines)}```",
            color=discord.Color.blurple(),
        )
        chart = await self._index_chart(session, chart_specs, range_key)
        if not chart:
            return embed, None
        if range_key != "1D":
            embed.set_footer(text=f"Chart: {self.RANGE_LABELS.get(range_key, range_key)} (% change over range)")
        embed.set_image(url=f"attachment://{chart_name}")
        return embed, discord.File(chart, filename=chart_name)

    async def _build_stock_quote(self, session, symbol: str, range_key: str):
        """Fetch a quote + range chart for one ticker. Returns (embed, file|None)
        or an error message string."""
        quotes = await self._fetch_quotes(session, [symbol])
        if not quotes or quotes[0].get("regularMarketPrice") is None:
            return f"Could not find a quote for **{symbol}**."
        q = quotes[0]
        symbol = q.get("symbol", symbol)
        name = q.get("longName") or q.get("shortName") or symbol
        price = q["regularMarketPrice"]
        change = q.get("regularMarketChange", 0.0)
        pct = q.get("regularMarketChangePercent", 0.0)

        def quote_line(label: str, prefix: str) -> str | None:
            p = q.get(f"{prefix}Price")
            if p is None:
                return None
            t = q.get(f"{prefix}Time")
            ts = datetime.fromtimestamp(t, tz=ET_ZONE).strftime("%Y-%m-%d %H:%M:%S") if t else "?"
            return (
                f"{label}: {p:,.2f} ({q.get(f'{prefix}Change', 0.0):+,.2f},"
                f" {q.get(f'{prefix}ChangePercent', 0.0):+.2f}%) ({ts})"
            )

        chart, range_stats = await self._price_chart(session, symbol, range_key)

        state = q.get("marketState", "")
        lines = [quote_line("Market Hours", "regularMarket")]
        if state.startswith("PRE"):
            pre = quote_line("Premarket", "preMarket")
            if pre:
                lines.insert(0, pre)
        elif state.startswith("POST") or state == "CLOSED":
            post = quote_line("After Hours", "postMarket")
            if post:
                lines.insert(0, post)
        # Range performance line (skip for the 1D intraday view, already shown above)
        if range_key != "1D" and range_stats and range_stats["baseline"]:
            base = range_stats["baseline"]
            last_p = range_stats["last"]
            r_chg = last_p - base
            r_pct = r_chg / base * 100 if base else 0.0
            label = self.RANGE_LABELS.get(range_key, range_key)
            lines.append(f"{label}: {last_p:,.2f} ({r_chg:+,.2f}, {r_pct:+.2f}%)")
        lines += [
            f"Day volume: {_abbrev_number(q.get('regularMarketVolume'))}"
            f" ({_abbrev_number(q.get('averageDailyVolume10Day'))} 10 day avg)",
            f"Day range: {q.get('regularMarketDayLow', 0):,.2f} - {q.get('regularMarketDayHigh', 0):,.2f}",
            f"52w range: {q.get('fiftyTwoWeekLow', 0):,.2f} - {q.get('fiftyTwoWeekHigh', 0):,.2f}",
        ]
        last = []
        if q.get("marketCap") is not None:
            last.append(f"Market Cap: {_abbrev_number(q['marketCap'])}")
        if q.get("trailingPE") is not None:
            last.append(f"P/E: {q['trailingPE']:.2f}")
        if last:
            lines.append(", ".join(last))

        embed = discord.Embed(
            title=f"{name} ({symbol})",
            url=f"https://finance.yahoo.com/quote/{urllib.parse.quote(symbol)}",
            description=f"```{chr(10).join(lines)}```",
            color=discord.Color.green() if change >= 0 else discord.Color.red(),
        )
        if chart:
            embed.set_image(url="attachment://chart.png")
            return embed, discord.File(chart, filename="chart.png")
        return embed, None

    @app_commands.command(name="stock", description="Stock quote for a ticker, or the major indexes if omitted")
    @app_commands.describe(
        ticker="Ticker symbol (e.g. AAPL); omit for Dow/S&P 500/Nasdaq",
        range="Chart time range (default 1D)",
    )
    @app_commands.choices(range=[
        app_commands.Choice(name="1 Hour",  value="1H"),
        app_commands.Choice(name="1 Day",   value="1D"),
        app_commands.Choice(name="5 Days",  value="5D"),
        app_commands.Choice(name="30 Days", value="30D"),
        app_commands.Choice(name="6 Months", value="6M"),
        app_commands.Choice(name="Year to Date", value="YTD"),
        app_commands.Choice(name="1 Year",  value="1Y"),
        app_commands.Choice(name="5 Years", value="5Y"),
    ])
    async def stock(self, interaction: discord.Interaction, ticker: str = None,
                    range: app_commands.Choice[str] = None):
        await interaction.response.defer()

        session = await self.bot.mlb_client.get_session()

        if ticker:
            range_key = range.value if range else "1D"
            symbol = ticker.strip().upper()
            result = await self._build_stock_quote(session, symbol, range_key)
            if isinstance(result, str):
                await interaction.followup.send(result)
                return
            embed, file = result
            view = OptionView(
                list(self.CHART_RANGES), range_key,
                lambda rk: self._build_stock_quote(session, symbol, rk),
            )
            if file:
                view.message = await interaction.followup.send(embed=embed, file=file, view=view)
            else:
                view.message = await interaction.followup.send(embed=embed, view=view)
            return

        # No ticker — market summary
        range_key = range.value if range else "1D"
        result = await self._build_market_summary(session, range_key)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, file = result
        view = OptionView(
            list(self.CHART_RANGES), range_key,
            lambda rk: self._build_market_summary(session, rk),
        )
        if file:
            view.message = await interaction.followup.send(embed=embed, file=file, view=view)
        else:
            view.message = await interaction.followup.send(embed=embed, view=view)

    @app_commands.command(name="weather", description="Get the current weather for a location")
    @app_commands.describe(location="City, zip code, or address (e.g. Washington DC, 20001)")
    async def weather(self, interaction: discord.Interaction, location: str):
        await interaction.response.defer()

        session = await self.bot.mlb_client.get_session()

        # Pre-geocode through Nominatim so wttr.in doesn't pick a foreign location.
        # Zip codes: hard-restrict to US. Everything else: soft-bias toward US.
        is_us_zip = location.strip().replace('-', '').isdigit() and len(location.strip()) in (5, 9)
        geo_bias = "countrycodes=us" if is_us_zip else "viewbox=-125,24,-66,50&bounded=0"
        geo_url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(location)}&format=json&limit=1&{geo_bias}"
        geo_name = None
        geo_lat = geo_lon = None
        try:
            async with session.get(geo_url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                geo_data = await resp.json() if resp.status == 200 else []
            if geo_data:
                geo_lat, geo_lon = geo_data[0]['lat'], geo_data[0]['lon']
                wttr_query = urllib.parse.quote(f"{geo_lat},{geo_lon}")
                geo_name = geo_data[0].get('display_name', '').split(',')[0].strip() or None
            else:
                wttr_query = urllib.parse.quote(location)
        except Exception:
            wttr_query = urllib.parse.quote(location)

        url = f"https://wttr.in/{wttr_query}?format=j1"
        try:
            async with session.get(url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                if resp.status != 200:
                    await interaction.followup.send(f"Could not fetch weather for **{location}**.")
                    return
                data = await resp.json(content_type=None)
        except Exception as e:
            await interaction.followup.send(f"Error fetching weather: {e}")
            return

        aqi = None
        waqi_token = os.environ.get("WAQI_TOKEN")
        if geo_lat is not None and waqi_token:
            try:
                aqi_url = f"https://api.waqi.info/feed/geo:{geo_lat};{geo_lon}/?token={waqi_token}"
                async with session.get(aqi_url) as resp:
                    if resp.status == 200:
                        aqi_data = await resp.json()
                        if aqi_data.get("status") == "ok":
                            aqi = aqi_data.get("data", {}).get("aqi")
            except Exception:
                aqi = None

        current = data.get("current_condition", [{}])[0]
        area = data.get("nearest_area", [{}])[0]
        hourly = data.get("weather", [{}])[0].get("hourly", [])

        wttr_name = area.get("areaName", [{}])[0].get("value", location)
        region = area.get("region", [{}])[0].get("value", "")
        country = area.get("country", [{}])[0].get("value", "")
        wttr_location = wttr_name
        if region and region != wttr_name:
            wttr_location += f", {region}"
        if country and country not in ("United States of America", ""):
            wttr_location += f", {country}"
        area_name = geo_name or wttr_name
        location_str = area_name
        if region and region != area_name:
            location_str += f", {region}"
        if country and country not in ("United States of America", ""):
            location_str += f", {country}"

        desc = current.get("weatherDesc", [{}])[0].get("value", "Unknown")
        temp_f = current.get("temp_F", "?")
        temp_c = current.get("temp_C", "?")
        feels_f = current.get("FeelsLikeF", "?")
        feels_c = current.get("FeelsLikeC", "?")
        humidity = current.get("humidity", "?")
        wind_mph = current.get("windspeedMiles", "?")
        wind_dir = current.get("winddir16Point", "")
        uv = current.get("uvIndex", "?")
        visibility = current.get("visibility", "?")
        precip = current.get("precipInches", "0.0")

        icon = _desc_to_icon(desc)

        wind_str = f"{wind_mph} mph {wind_dir}".strip()

        embed = discord.Embed(
            title=f"{icon} {desc} — {location_str}",
            color=discord.Color.blue()
        )
        embed.add_field(name="Temperature", value=f"{temp_f}°F / {temp_c}°C", inline=True)
        embed.add_field(name="Feels Like", value=f"{feels_f}°F / {feels_c}°C", inline=True)
        embed.add_field(name="Humidity", value=f"{humidity}%", inline=True)
        embed.add_field(name="Wind", value=wind_str, inline=True)
        embed.add_field(name="UV Index", value=str(uv), inline=True)
        embed.add_field(name="Visibility", value=f"{visibility} mi", inline=True)
        if float(precip) > 0:
            embed.add_field(name="Precipitation", value=f"{precip} in", inline=True)
        if isinstance(aqi, (int, float)) and aqi > 50:
            aqi_label, aqi_emoji = _aqi_category(round(aqi))
            embed.add_field(name="Air Quality", value=f"{aqi_emoji} {round(aqi)} ({aqi_label})", inline=True)

        hourly_by_time = {h.get("time"): h for h in hourly}
        forecast_parts = []
        for label, time_key in [("Morning", "900"), ("Noon", "1200"), ("Evening", "1800"), ("Night", "2100")]:
            h = hourly_by_time.get(time_key)
            if h:
                h_desc = h.get("weatherDesc", [{}])[0].get("value", "")
                h_icon = _desc_to_icon(h_desc)
                h_temp = h.get("tempF", "?")
                forecast_parts.append(f"`{label:<7}` {h_icon} {h_desc} · {h_temp}°F")
        if forecast_parts:
            embed.add_field(name="Today's Forecast", value="\n".join(forecast_parts), inline=False)

        if geo_name and wttr_location != location_str:
            embed.set_footer(text=f"Nearest station: {wttr_location}")

        await interaction.followup.send(embed=embed)

    @app_commands.command(name="forecast", description="3-day weather forecast for a location")
    @app_commands.describe(location="City, zip code, or address (e.g. Washington DC, 20001)")
    async def forecast(self, interaction: discord.Interaction, location: str):
        await interaction.response.defer()

        session = await self.bot.mlb_client.get_session()

        is_us_zip = location.strip().replace('-', '').isdigit() and len(location.strip()) in (5, 9)
        geo_bias = "countrycodes=us" if is_us_zip else "viewbox=-125,24,-66,50&bounded=0"
        geo_url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(location)}&format=json&limit=1&{geo_bias}"
        geo_name = None
        try:
            async with session.get(geo_url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                geo_data = await resp.json() if resp.status == 200 else []
            if geo_data:
                wttr_query = urllib.parse.quote(f"{geo_data[0]['lat']},{geo_data[0]['lon']}")
                geo_name = geo_data[0].get('display_name', '').split(',')[0].strip() or None
            else:
                wttr_query = urllib.parse.quote(location)
        except Exception:
            wttr_query = urllib.parse.quote(location)

        url = f"https://wttr.in/{wttr_query}?format=j1"
        try:
            async with session.get(url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                if resp.status != 200:
                    await interaction.followup.send(f"Could not fetch forecast for **{location}**.")
                    return
                data = await resp.json(content_type=None)
        except Exception as e:
            await interaction.followup.send(f"Error fetching forecast: {e}")
            return

        area = data.get("nearest_area", [{}])[0]
        wttr_name = area.get("areaName", [{}])[0].get("value", location)
        region    = area.get("region", [{}])[0].get("value", "")
        country   = area.get("country", [{}])[0].get("value", "")
        wttr_location = wttr_name
        if region and region != wttr_name:
            wttr_location += f", {region}"
        if country and country not in ("United States of America", ""):
            wttr_location += f", {country}"
        area_name = geo_name or wttr_name
        location_str = area_name
        if region and region != area_name:
            location_str += f", {region}"
        if country and country not in ("United States of America", ""):
            location_str += f", {country}"

        days = data.get("weather", [])
        embed = discord.Embed(title=f"📅 3-Day Forecast — {location_str}", color=discord.Color.blue())

        for i, day in enumerate(days[:3]):
            if i == 0:
                day_label = "Today"
            elif i == 1:
                day_label = "Tomorrow"
            else:
                try:
                    day_label = datetime.strptime(day.get("date", ""), "%Y-%m-%d").strftime("%A")
                except Exception:
                    day_label = day.get("date", f"Day {i+1}")

            max_f  = day.get("maxtempF", "?")
            min_f  = day.get("mintempF", "?")

            desc = day.get("hourly", [{}])[4].get("weatherDesc", [{}])[0].get("value", "")
            icon = _desc_to_icon(desc)
            value = f"{icon} {desc}\nHigh **{max_f}°F** · Low **{min_f}°F**"
            embed.add_field(name=day_label, value=value, inline=False)

        if geo_name and wttr_location != location_str:
            embed.set_footer(text=f"Nearest station: {wttr_location}")

        await interaction.followup.send(embed=embed)

    @app_commands.command(name="snow", description="NWS storm total snow forecast map for a location (default: DC)")
    @app_commands.describe(location="US city, zip code, or address (e.g. Malone NY, 20001); omit for DC")
    async def snow(self, interaction: discord.Interaction, location: str | None = None):
        await interaction.response.defer()
        session = await self.bot.mlb_client.get_session()
        headers = {"User-Agent": "discord-bot/1.0"}   # weather.gov rejects requests with no User-Agent

        office, place = SNOW_DEFAULT_OFFICE, ""
        if location:
            geo_url = ("https://nominatim.openstreetmap.org/search?"
                       + urllib.parse.urlencode({"q": location, "format": "json", "limit": 1, "countrycodes": "us"}))
            try:
                async with session.get(geo_url, headers=headers) as resp:
                    geo = await resp.json() if resp.status == 200 else []
                if not geo:
                    await interaction.followup.send(f"Could not find a US location: **{location}**")
                    return
                place = f" for {short_place_name(geo[0].get('display_name', location))}"
                points = f"https://api.weather.gov/points/{float(geo[0]['lat']):.4f},{float(geo[0]['lon']):.4f}"
                async with session.get(points, headers=headers) as resp:
                    data = await resp.json() if resp.status == 200 else {}
                office = (data.get("properties") or {}).get("gridId", "").lower()
            except Exception as e:
                await interaction.followup.send(f"Error looking up location: {e}")
                return
            if not office:
                await interaction.followup.send(f"NWS doesn't cover **{location}**.")
                return

        try:
            async with session.get(snow_map_url(office), headers=headers) as resp:
                image = await resp.read() if resp.status == 200 else None
        except Exception as e:
            await interaction.followup.send(f"Error fetching the snow map: {e}")
            return
        if not image:
            await interaction.followup.send(
                f"NWS {office.upper()} doesn't have a snow map posted right now "
                f"(<https://www.weather.gov/{office}/winter>).")
            return
        await interaction.followup.send(
            f"❄️ NWS {office.upper()} storm total snow{place} · <https://www.weather.gov/{office}/winter>",
            file=discord.File(io.BytesIO(image), "snow.jpg"))

    @app_commands.command(name="radar", description="Show a weather radar map for a location (default: Nationals Park)")
    @app_commands.describe(location="City, zip code, or address (e.g. Washington DC, 20001); omit for default")
    async def radar(self, interaction: discord.Interaction, location: str = None):
        await interaction.response.defer()

        session = await self.bot.mlb_client.get_session()

        if not location:
            # Fixed coordinates: geocoding "Nationals Park" can return a youth field in Aberdeen, MD
            lat, lon = RADAR_DEFAULT_LAT_LON
            display_name = "Nationals Park"
        else:
            # 1. Geocode via Nominatim; bias to US for bare zip codes
            is_us_zip = location.strip().replace('-', '').isdigit() and len(location.strip()) in (5, 9)
            geo_bias = "countrycodes=us" if is_us_zip else "viewbox=-125,24,-66,50&bounded=0"
            geo_url = f"https://nominatim.openstreetmap.org/search?q={urllib.parse.quote(location)}&format=json&limit=1&{geo_bias}"
            try:
                async with session.get(geo_url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                    geo_data = await resp.json() if resp.status == 200 else []
            except Exception as e:
                await interaction.followup.send(f"Error geocoding location: {e}")
                return

            if not geo_data:
                await interaction.followup.send(f"Could not find location: **{location}**")
                return

            lat = float(geo_data[0]['lat'])
            lon = float(geo_data[0]['lon'])
            display_name = geo_data[0].get('display_name', location).split(',')[0].strip()

        view = RadarView(lambda zoom, animate: self._render_radar(lat, lon, display_name, zoom, animate))
        result = await view.render(RADAR_DEFAULT_ZOOM, False)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, file = result
        view.message = await interaction.followup.send(embed=embed, file=file, view=view)

    async def _render_radar(self, lat: float, lon: float, display_name: str, zoom: int, animate: bool = False):
        """Radar map centered on (lat, lon) at the given map zoom: a JPEG of the latest frame,
        or an animated GIF of the recent past frames. Returns (embed, file) or an error string."""
        # Compute center tile and exact sub-tile pixel position of the query point
        gx, gy = _lat_lon_to_pixel(lat, lon, zoom)  # global pixel at this zoom
        cx = int(gx // TILE_SIZE)
        cy = int(gy // TILE_SIZE)

        # Fetch a GRID×GRID tile canvas so we have enough room to crop centered on (gx, gy)
        half = GRID // 2  # 2 for a 5×5 grid
        map_offsets = [(dx, dy) for dy in range(-half, half + 1) for dx in range(-half, half + 1)]
        canvas_size = TILE_SIZE * GRID  # 1280×1280
        x0_px, y0_px = (cx - half) * TILE_SIZE, (cy - half) * TILE_SIZE  # canvas top-left, global px

        # Output window: OUTPUT_SIZE square centered on the query point (canvas px, then global px)
        qx, qy = int(gx - x0_px), int(gy - y0_px)
        half_out = OUTPUT_SIZE // 2
        left = max(0, min(qx - half_out, canvas_size - OUTPUT_SIZE))
        top = max(0, min(qy - half_out, canvas_size - OUTPUT_SIZE))
        out_gx, out_gy = x0_px + left, y0_px + top

        loop = asyncio.get_running_loop()

        # Use a dedicated session with a higher connector limit for concurrent tile fetching
        connector = aiohttp.TCPConnector(limit=50)
        async with aiohttp.ClientSession(connector=connector) as tile_session:
            async def fetch(url, timeout=10):
                try:
                    async with tile_session.get(url, headers={"User-Agent": "discord-bot/1.0"}, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                        if resp.status == 200:
                            return await resp.read()
                except Exception:
                    pass
                return None

            def map_layer(url_fmt):
                return asyncio.gather(*[
                    fetch(url_fmt.format(z=zoom, x=cx + dx, y=cy + dy)) for dx, dy in map_offsets
                ])

            async def fetch_radar(src):
                """Radar frames from a RainViewer-compatible source as OUTPUT_SIZE images aligned
                to the output window. Returns [(image, epoch_secs)] oldest → newest, or None."""
                meta_raw = await fetch(src["meta"], timeout=6)
                try:
                    meta = json.loads(meta_raw) if meta_raw else {}
                except Exception:
                    meta = {}
                past_frames = meta.get('radar', {}).get('past', [])
                if not past_frames or 'host' not in meta:
                    return None
                frames = past_frames[-RADAR_ANIM_FRAMES:] if animate else past_frames[-1:]
                radar_zoom = min(zoom, src["max_zoom"])
                scale = 2 ** (zoom - radar_zoom)  # base-map tiles per radar tile, per axis
                span = TILE_SIZE * scale  # map-zoom pixels covered by one radar tile
                rx_min, rx_max = out_gx // span, (out_gx + OUTPUT_SIZE - 1) // span
                ry_min, ry_max = out_gy // span, (out_gy + OUTPUT_SIZE - 1) // span
                offsets = [(rx, ry) for ry in range(ry_min, ry_max + 1) for rx in range(rx_min, rx_max + 1)]
                per_frame = await asyncio.gather(*[
                    asyncio.gather(*[
                        fetch(f"{meta['host']}{frame['path']}/256/{radar_zoom}/{rx}/{ry}/{src['style']}.png")
                        for rx, ry in offsets
                    ])
                    for frame in frames
                ])

                def assemble(results):
                    r_cols, r_rows = rx_max - rx_min + 1, ry_max - ry_min + 1
                    canvas = Image.new('RGBA', (r_cols * TILE_SIZE, r_rows * TILE_SIZE), (0, 0, 0, 0))
                    for (rx, ry), data in zip(offsets, results):
                        if data:
                            tile = Image.open(io.BytesIO(data))
                            if src["skip_palette_tiles"] and tile.mode == 'P':  # RainViewer error tile
                                continue
                            canvas.paste(tile.convert('RGBA'), ((rx - rx_min) * TILE_SIZE, (ry - ry_min) * TILE_SIZE))
                    if scale > 1:  # smooth upscale; NEAREST leaves stair-stepped edges
                        canvas = canvas.resize((r_cols * span, r_rows * span), Image.Resampling.BILINEAR)
                    crop_x, crop_y = out_gx - rx_min * span, out_gy - ry_min * span
                    return canvas.crop((crop_x, crop_y, crop_x + OUTPUT_SIZE, crop_y + OUTPUT_SIZE))

                def assemble_all():
                    return [(assemble(r), f['time']) for f, r in zip(frames, per_frame) if any(r)]

                imgs = await loop.run_in_executor(None, assemble_all)
                return imgs or None

            async def radar_with_fallback():
                for src in RADAR_SOURCES:
                    result = await fetch_radar(src)
                    if result:
                        return src, result
                    print(f"[radar] {src['name']} unavailable, trying next source")
                return None

            map_results, roads_results, labels_results, radar = await asyncio.gather(
                map_layer(BASE_TILE_URL),
                map_layer(ROADS_TILE_URL),
                map_layer(LABELS_TILE_URL),
                radar_with_fallback(),
            )

        if not radar:
            return "Radar data is currently unavailable."
        radar_src, radar_frames = radar

        def build():
            def stitch(results, background):
                img = Image.new('RGBA', (canvas_size, canvas_size), background)
                for i, (dx, dy) in enumerate(map_offsets):
                    if results[i]:
                        tile = Image.open(io.BytesIO(results[i])).convert('RGBA')
                        img.paste(tile, ((dx + half) * TILE_SIZE, (dy + half) * TILE_SIZE))
                return img.crop((left, top, left + OUTPUT_SIZE, top + OUTPUT_SIZE))

            # Base map (no labels) under the radar; transparent roads/labels layers drawn over it
            base_img = stitch(map_results, (180, 180, 180, 255))
            roads_img = stitch(roads_results, (0, 0, 0, 0))
            labels_img = stitch(labels_results, (0, 0, 0, 0))

            out_frames = []
            for overlay, frame_time in radar_frames:
                if RADAR_OPACITY < 1.0:
                    overlay.putalpha(overlay.getchannel('A').point(lambda a: int(a * RADAR_OPACITY)))
                img = Image.alpha_composite(base_img, overlay)
                img = Image.alpha_composite(img, roads_img)
                img = Image.alpha_composite(img, labels_img)
                _draw_location_marker(img, qx - left, qy - top)
                if radar_src["legend"]:
                    img = _draw_radar_legend(img)
                if animate:
                    img = _draw_frame_time(img, frame_time)
                out_frames.append(img.convert('RGB'))

            buf = io.BytesIO()
            if animate:
                _save_gif(buf, out_frames)
            else:
                out_frames[-1].save(buf, format='JPEG', quality=85)
            buf.seek(0)
            return buf

        try:
            buf = await loop.run_in_executor(None, build)
        except Exception as e:
            print(f"[radar] build error: {e}")
            return "Error generating radar image."

        filename = "radar.gif" if animate else "radar.jpg"
        newest = radar_frames[-1][1]
        mins = max(0, int(time.time() - newest) // 60)
        footer = f"Map: Esri, HERE, Garmin, © OpenStreetMap contributors · Radar: {radar_src['name']} · "
        if animate:
            loop_mins = (newest - radar_frames[0][1]) // 60
            footer += f"Loop: past {loop_mins // 60}h {loop_mins % 60:02d}m · Latest {mins} min ago"
        else:
            footer += f"Updated {mins} minute{'s' if mins != 1 else ''} ago"
        embed = discord.Embed(title=f"🌧️ Radar — {display_name}", color=discord.Color.blue())
        embed.set_image(url=f"attachment://{filename}")
        embed.set_footer(text=footer)
        return embed, discord.File(buf, filename=filename)

    @app_commands.command(name="polymarket", description="Search Polymarket prediction markets for current odds")
    @app_commands.describe(search="Keyword to search for (e.g. 'fed rate', 'election', 'nba finals')")
    async def polymarket(self, interaction: discord.Interaction, search: str):
        await interaction.response.defer()

        session = await self.bot.mlb_client.get_session()
        url = (
            "https://gamma-api.polymarket.com/public-search"
            f"?q={urllib.parse.quote(search)}&limit_per_type=8&events_status=active"
        )
        try:
            async with session.get(url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                if resp.status != 200:
                    await interaction.followup.send("Error reaching Polymarket.")
                    return
                data = await resp.json(content_type=None)
        except Exception as e:
            await interaction.followup.send(f"Error fetching Polymarket data: {e}")
            return

        events = data.get("events") or []
        if not events:
            await interaction.followup.send(f"No open Polymarket markets found for **{search}**.")
            return

        # Polymarket's search ranks broadly (tags/related topics count), so it
        # readily surfaces events that don't actually mention the query terms
        # (e.g. "Which party will win the Senate?" for a "Maine senate" search).
        # Prefer events whose title contains every search term; only fall back
        # to the full unfiltered result set if none do.
        terms = self._normalize_search_text(search).split()
        if terms:
            title_matches = [
                ev for ev in events
                if all(t in self._normalize_search_text(ev.get("title") or "") for t in terms)
            ]
            if title_matches:
                events = title_matches

        lines = []
        event_options = []  # [{"event_title", "markets": [{"label", "token_id"}, ...]}, ...] — feeds the chart dropdown
        shown_events = events[:6]
        # A single matched event means there's no ambiguity to trim for — show
        # all its live outcomes instead of the usual per-event cap.
        per_event_cap = 20 if len(shown_events) == 1 else 10
        for ev in shown_events:
            title = ev.get("title") or ev.get("ticker") or ""
            # Placeholder outcomes (e.g. "Person A", "Party C") that Polymarket
            # scaffolds into multi-outcome events have zero liquidity — drop them.
            live_markets = [m for m in (ev.get("markets") or []) if float(m.get("liquidity") or 0) > 0]
            markets = sorted(
                live_markets,
                key=lambda m: (float(m.get("bestBid") or 0) + float(m.get("bestAsk") or 0)) / 2,
                reverse=True,
            )[:per_event_cap]
            if not markets:
                continue
            lines.append(f"» {title}")
            event_markets = []
            for m in markets:
                label = m.get("groupItemTitle") or ""
                if not label:
                    try:
                        outcomes = json.loads(m.get("outcomes") or "[]")
                    except (json.JSONDecodeError, TypeError):
                        outcomes = []
                    question = m.get("question") or ""
                    label = outcomes[0] if outcomes and question.strip() == title.strip() else question
                label = label[:30]
                bid = float(m.get("bestBid") or 0) * 100
                ask = float(m.get("bestAsk") or 0) * 100
                lines.append(f"    {label:<30} Yes {bid:>3.0f}% / {ask:>3.0f}%")

                try:
                    token_ids = json.loads(m.get("clobTokenIds") or "[]")
                except (json.JSONDecodeError, TypeError):
                    token_ids = []
                if len(markets) == 1 and len(token_ids) >= 2:
                    # Single-market (binary) event, e.g. Yes/No or TeamA/TeamB —
                    # chart both sides of that one market against each other.
                    try:
                        outcomes = json.loads(m.get("outcomes") or "[]")
                    except (json.JSONDecodeError, TypeError):
                        outcomes = []
                    for i, tid in enumerate(token_ids[:2]):
                        oc_label = (outcomes[i] if i < len(outcomes) else label)[:30]
                        event_markets.append({"label": oc_label, "token_id": tid})
                elif token_ids:
                    event_markets.append({"label": label, "token_id": token_ids[0]})
            if len(event_markets) >= 2 and len(event_options) < 25:
                event_options.append({"event_title": title, "markets": event_markets})
            lines.append("")

        text = "\n".join(lines).strip()
        if not text:
            await interaction.followup.send(f"No open Polymarket markets found for **{search}**.")
            return
        if len(text) > 3900:
            text = text[:3900] + "\n…"

        embed = discord.Embed(
            title=f"🔮 Polymarket — \"{search}\"",
            url="https://polymarket.com",
            description=f"```{text}```",
            color=discord.Color.blue(),
        )
        footer = "Best bid / best ask, as implied probability (%)"
        if event_options:
            footer += " · pick a market below to chart its price history"
        embed.set_footer(text=footer)

        view = PolymarketChartView(self, event_options) if event_options else None
        await interaction.followup.send(embed=embed, view=view)

    async def _send_polymarket_event_chart(self, interaction: discord.Interaction, event_option: dict,
                                           range_key: str = POLY_DEFAULT_RANGE):
        result = await self._build_polymarket_event_chart(event_option, range_key)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, file = result
        view = OptionView(
            list(POLY_RANGES), range_key,
            lambda rk: self._build_polymarket_event_chart(event_option, rk),
        )
        view.message = await interaction.followup.send(embed=embed, file=file, view=view)

    async def _build_polymarket_event_chart(self, event_option: dict, range_key: str):
        """Fetch price history for every outcome in the event and render the
        overlay chart. Returns (embed, file) or an error message string."""
        session = await self.bot.mlb_client.get_session()
        event_title = event_option["event_title"]
        outcome_markets = event_option["markets"]
        interval, fidelity, range_label = POLY_RANGES.get(range_key, POLY_RANGES[POLY_DEFAULT_RANGE])

        async def fetch(m):
            url = (
                "https://clob.polymarket.com/prices-history"
                f"?market={urllib.parse.quote(m['token_id'])}&interval={interval}&fidelity={fidelity}"
            )
            try:
                async with session.get(url, headers={"User-Agent": "discord-bot/1.0"}) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.json(content_type=None)
            except Exception:
                return None
            history = data.get("history") or []
            points = [(h["t"], h["p"] * 100) for h in history if h.get("p") is not None]
            return points if len(points) >= 2 else None

        results = await asyncio.gather(*(fetch(m) for m in outcome_markets))

        raw_series = []
        for m, points in zip(outcome_markets, results):
            if points:
                raw_series.append({"label": m["label"], "points": points, "last": points[-1][1]})

        if len(raw_series) < 2:
            return f"Not enough price history to chart **{event_title}** ({range_label.lower()})."

        # Drop outcomes that never rise meaningfully above 0% so they don't
        # clutter the plot as flat lines along the axis, but keep at least
        # two series so there's still something to compare.
        NEGLIGIBLE_THRESHOLD = 2.0
        notable = [s for s in raw_series if max(p for _, p in s["points"]) >= NEGLIGIBLE_THRESHOLD]
        if len(notable) >= 2:
            raw_series = notable
        raw_series.sort(key=lambda s: s["last"], reverse=True)

        series = [
            {**s, "color": color}
            for s, color in zip(raw_series, POLY_CHART_COLORS)
        ]

        tz_offset = datetime.now(ET_ZONE).utcoffset().total_seconds()
        loop = asyncio.get_event_loop()
        chart = await loop.run_in_executor(None, generate_market_chart, series, tz_offset, range_label)

        embed = discord.Embed(
            title=f"🔮 {event_title}",
            description="*Implied probability (%) over time*",
            color=discord.Color.blue(),
        )
        embed.set_image(url="attachment://poly_chart.png")
        return embed, discord.File(chart, filename="poly_chart.png")


async def setup(bot):
    await bot.add_cog(ExtendedSlash(bot))
