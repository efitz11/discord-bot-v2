"""Guess-the-player quiz: show one anonymized season stat line, the channel names the player.

Picks lean heavily toward recognizable players: the pool is qualified seasons (batting-title
or ERA-title qualifiers) from the last POOL_SEASONS years, and each player is weighted by how
many such seasons they had plus their All-Star selections. Pure helpers (scoring, formatting,
picking) are separate from the async MLB Stats API fetchers so they can be unit tested.
"""
from __future__ import annotations

import asyncio
import random

from core import chains
from core.quiz import Slot

BASE_URL = chains.BASE_URL
POOL_SEASONS = 20
ALL_STAR_WEIGHT = 3      # one All-Star selection counts as much as this many qualified seasons
WEIGHT_POWER = 1.5       # >1 tilts picks further toward stars
MIN_QUALIFIED = 3        # players with no All-Star nods need this many qualified seasons
ALL_STAR_SEASON_WEIGHT = 3   # a player's All-Star seasons are this much likelier to be the one shown


def recognizability(qualified: int, all_stars: int) -> float:
    """Pick weight for a player; 0 means too obscure to use."""
    if all_stars == 0 and qualified < MIN_QUALIFIED:
        return 0.0
    return float(qualified + ALL_STAR_WEIGHT * all_stars) ** WEIGHT_POWER


def last_complete_season(year: int, month: int) -> int:
    """Seasons are only shown once finished (stat lines from April would be tiny)."""
    return year if month >= 10 else year - 1


def _table(cols: list[tuple[str, str]]) -> str:
    widths = [max(len(h), len(v)) for h, v in cols]
    head = "  ".join(h.rjust(w) for (h, _), w in zip(cols, widths))
    vals = "  ".join(v.rjust(w) for (_, v), w in zip(cols, widths))
    return f"{head}\n{vals}"


def stat_line(group: str, stat: dict) -> str:
    """Two short tables (narrow enough for phones) inside a code block."""
    g = lambda k: str(stat.get(k, "-"))
    if group == "hitting":
        rows = [[("G", g("gamesPlayed")), ("PA", g("plateAppearances")), ("AVG", g("avg")),
                 ("OBP", g("obp")), ("SLG", g("slg"))],
                [("HR", g("homeRuns")), ("RBI", g("rbi")), ("R", g("runs")), ("SB", g("stolenBases")),
                 ("BB", g("baseOnBalls")), ("SO", g("strikeOuts"))]]
    else:
        rows = [[("W-L", f"{g('wins')}-{g('losses')}"), ("ERA", g("era")), ("G", g("gamesPitched")),
                 ("GS", g("gamesStarted")), ("IP", g("inningsPitched"))],
                [("SO", g("strikeOuts")), ("BB", g("baseOnBalls")), ("H", g("hits")),
                 ("HR", g("homeRuns")), ("WHIP", g("whip"))]]
    return "```\n" + "\n\n".join(_table(r) for r in rows) + "\n```"


def make_slot(season: dict, team_hint: bool = True) -> Slot:
    """Hints, in order: year and league, position and age, team (unless the quiz is already
    limited to one team), then initials (automatic)."""
    team = season["team"] or f"{season['num_teams']} teams"
    return Slot(label="Player", answer=f"{season['name']} ({season['season']} {team})",
                hint=f"{season['season']} · {season['league']}",
                extra_hints=[f"{season['pos']} · age {season['age']}"] + ([team] if team_hint else []))


def pick(pool: dict[int, dict], recent: set[int], rng: random.Random | None = None) -> dict | None:
    """Pick a player (fresh ones first, weighted by recognizability), then one of their seasons."""
    rng = rng or random.Random()
    weights = {pid: p["weight"] for pid, p in pool.items() if p["weight"] > 0 and p["seasons"]}
    if not weights:
        return None
    fresh = [p for p in weights if p not in recent]
    pid = chains.weighted_order(fresh or list(weights), weights, rng)[0]
    seasons = pool[pid]["seasons"]
    return rng.choices(seasons, [ALL_STAR_SEASON_WEIGHT if s["all_star"] else 1 for s in seasons])[0]


def build_pool(stat_pages: list[tuple[int, str, dict]], all_stars: set[tuple[int, int]],
               abbrevs: dict[int, str], team_id: int | None = None) -> dict[int, dict]:
    """From qualified-season stat pages [(season, group, json)] and {(player id, season)} All-Star
    picks: {player id: {"weight", "seasons": [season dicts]}}. With `team_id`, only that team's
    seasons are offered, but recognizability still counts the whole career."""
    pool: dict[int, dict] = {}
    qualified: dict[int, int] = {}
    for season, group, data in stat_pages:
        for sp in (data.get("stats") or [{}])[0].get("splits", []):
            pid = sp["player"]["id"]
            qualified[pid] = qualified.get(pid, 0) + 1
            tid = sp.get("team", {}).get("id")
            if team_id and tid != team_id:
                continue
            stat = sp.get("stat", {})
            pos = "SP" if group == "pitching" else sp.get("position", {}).get("abbreviation", "?")
            pool.setdefault(pid, {"seasons": []})["seasons"].append({
                "id": pid, "name": sp["player"]["fullName"], "season": season, "group": group,
                "team": chains.team_abbrev(tid, season, abbrevs) if tid else "",
                "num_teams": int(sp.get("numTeams", 1) or 1),
                "league": sp.get("league", {}).get("name", "?"), "pos": pos,
                "age": stat.get("age", "?"), "stat": stat, "all_star": (pid, season) in all_stars,
            })
    # Every All-Star nod counts, including seasons they didn't qualify (relievers, injuries).
    stars: dict[int, int] = {}
    for pid, _ in all_stars:
        stars[pid] = stars.get(pid, 0) + 1
    for pid, p in pool.items():
        p["weight"] = recognizability(qualified[pid], stars.get(pid, 0))
        if team_id:   # long-tenured regulars over one-year rentals
            p["weight"] *= len(p["seasons"])
    return pool


# ── API ─────────────────────────────────────────────

async def fetch_pool(session, last_season: int, team_id: int | None = None) -> dict[int, dict]:
    seasons = range(last_season - POOL_SEASONS + 1, last_season + 1)

    async def stats(y: int, group: str):
        return y, group, await chains._get(
            session, f"/stats?stats=season&group={group}&season={y}&playerPool=QUALIFIED&sportId=1&limit=1000")

    async def stars(y: int, award: str):
        return y, await chains._get(session, f"/awards/{award}/recipients?season={y}")

    abbrevs = await chains.team_abbrevs(session)
    results = await asyncio.gather(
        *(stats(y, g) for y in seasons for g in ("hitting", "pitching")),
        *(stars(y, a) for y in seasons for a in ("ALAS", "NLAS")),
        return_exceptions=True)
    pages = [r for r in results if isinstance(r, tuple) and len(r) == 3]
    all_stars = {(a["player"]["id"], y) for r in results if isinstance(r, tuple) and len(r) == 2
                 for y, data in [r] for a in data.get("awards", []) if a.get("player")}
    return build_pool(pages, all_stars, abbrevs, team_id)
