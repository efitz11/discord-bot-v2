"""Career-chain quiz generator: players and the MLB teams they played for, in order.

Pure helpers (chain building, year formatting, picking) are separate from the async
MLB Stats API fetchers so they can be unit tested without the network.
"""
from __future__ import annotations

import asyncio
import random

from core.quiz import Slot

BASE_URL = "https://statsapi.mlb.com/api/v1"
MIN_STOPS = 4                 # chains shorter than this are too easy
MIN_CAREER_GAMES = {"hitting": 300, "pitching": 150}   # favorite-team mode: skip cup-of-coffee guys
MIN_CAREER_GAMES_ANY = {"hitting": 700, "pitching": 300}  # any-team mode: recognizable names only
POOL_SEASONS = 20             # how far back to look for players
# Favorite-team pool weight = games with the team (pitcher games count double, since
# pitchers appear in fewer games). Below the minimum is too obscure; the cap keeps
# franchise icons from showing up every single time.
PITCHER_GAME_WEIGHT = {"hitting": 1, "pitching": 2}
MIN_FAVORITE_WEIGHT = 20
MAX_FAVORITE_WEIGHT = 300
ANY_TEAM_MIN = {"plateAppearances": 350, "inningsPitched": 100, "gamesPitched": 55}

# Franchises whose abbreviation changed: (team id, last season of the old name, old abbreviation)
_OLD_ABBREVS = [(120, 2004, "MON"), (146, 2011, "FLA"), (133, 2024, "OAK"), (108, 2004, "ANA")]
_ABBREV_FIX = {"AZ": "ARI"}


def team_abbrev(team_id: int, season: int, abbrevs: dict[int, str]) -> str:
    for tid, last, old in _OLD_ABBREVS:
        if team_id == tid and season <= last:
            return old
    a = abbrevs.get(team_id, "?")
    return _ABBREV_FIX.get(a, a)


def build_chain(splits: list[dict], abbrevs: dict[int, str]) -> tuple[list[str], dict[str, list[int]], int]:
    """From yearByYear splits: (teams in order with repeats collapsed, {team: seasons}, career games)."""
    chain: list[str] = []
    years: dict[str, list[int]] = {}
    games = 0
    for sp in splits:
        team = sp.get("team")
        if not team or "id" not in team:
            continue              # the season-total row for traded players
        season = int(sp["season"])
        a = team_abbrev(team["id"], season, abbrevs)
        years.setdefault(a, [])
        if season not in years[a]:
            years[a].append(season)
        games += int(sp.get("stat", {}).get("gamesPlayed", 0) or 0)
        if not chain or chain[-1] != a:
            chain.append(a)
    return chain, years, games


def format_years(years: list[int]) -> str:
    """[2012, 2013, 2019, 2020] -> '2012–13, 2019–20'."""
    years = sorted(set(years))
    runs: list[list[int]] = []
    for y in years:
        if runs and y == runs[-1][-1] + 1:
            runs[-1].append(y)
        else:
            runs.append([y])
    return ", ".join(f"{r[0]}–{str(r[-1])[2:]}" if len(r) > 1 else str(r[0]) for r in runs)


def career_span(first: int, last: int) -> str:
    """2007, 2021 -> '2007–21'; 1999, 2012 -> '1999–2012'."""
    if first == last:
        return str(first)
    return f"{first}–{str(last)[2:]}" if first // 100 == last // 100 else f"{first}–{last}"


def make_slots(players: list[dict], favorite: str | None) -> list[Slot]:
    """Players (dicts with name, chain, years, pos) -> quiz slots, easiest (fewest stops) first.
    Hint: seasons with the favorite team, else position and career span."""
    players = sorted(players, key=lambda p: len(p["chain"]))
    slots = []
    for n, p in enumerate(players, 1):
        if favorite and favorite in p["years"]:
            hint = f"{format_years(p['years'][favorite])} · {p['pos']}"
        else:
            all_years = [y for ys in p["years"].values() for y in ys]
            hint = f"{p['pos']} · {career_span(min(all_years), max(all_years))}"
        slots.append(Slot(label=f"{n} · {' → '.join(p['chain'])}", answer=p["name"], hint=hint))
    return slots


def position(primary: str, splits: list[dict], group: str) -> str:
    """Primary position, with pitchers split into SP/RP by how many of their appearances were starts."""
    if group != "pitching":
        return primary
    rows = [sp.get("stat", {}) for sp in splits if sp.get("team", {}).get("id")]
    games = sum(int(r.get("gamesPitched", 0) or 0) for r in rows)
    starts = sum(int(r.get("gamesStarted", 0) or 0) for r in rows)
    return "SP" if games and starts * 2 >= games else "RP"


def qualifies(chain: list[str], games: int, group: str, favorite: str | None) -> bool:
    if len(chain) < MIN_STOPS:
        return False
    if favorite:
        return favorite in chain and games >= MIN_CAREER_GAMES[group]
    return games >= MIN_CAREER_GAMES_ANY[group]


# ── API ─────────────────────────────────────────────

async def _get(session, path: str) -> dict:
    async with session.get(BASE_URL + path) as resp:
        resp.raise_for_status()
        return await resp.json()


async def team_abbrevs(session) -> dict[int, str]:
    data = await _get(session, "/teams?sportId=1")
    return {t["id"]: t.get("abbreviation", "?") for t in data.get("teams", [])}


async def favorite_pool(session, team_id: int, last_season: int) -> dict[int, tuple[str, float]]:
    """Everyone who played for the team in the last POOL_SEASONS seasons:
    {person id: (group, weight)}, weighted by games with the team so regulars come up more often."""
    seasons = range(last_season - POOL_SEASONS + 1, last_season + 1)
    rosters = await asyncio.gather(
        *(_get(session, f"/teams/{team_id}/roster?rosterType=fullSeason&season={y}"
                        f"&hydrate=person(stats(type=season,group=[hitting,pitching],season={y},sportId=1))")
          for y in seasons),
        return_exceptions=True)
    groups: dict[int, str] = {}
    games: dict[int, int] = {}
    for r in rosters:
        if isinstance(r, BaseException):
            continue
        for entry in r.get("roster", []):
            person = entry["person"]
            group = "pitching" if entry.get("position", {}).get("code") == "1" else "hitting"
            groups[person["id"]] = group
            for st in person.get("stats", []):
                if st.get("group", {}).get("displayName") != group:
                    continue
                for sp in st.get("splits", []):
                    if sp.get("team", {}).get("id") == team_id:
                        g = sp.get("stat", {})
                        games[person["id"]] = games.get(person["id"], 0) + int(
                            g.get("gamesPlayed", g.get("gamesPitched", 0)) or 0)
    pool = {}
    for pid, group in groups.items():
        weight = games.get(pid, 0) * PITCHER_GAME_WEIGHT[group]
        if weight >= MIN_FAVORITE_WEIGHT:
            pool[pid] = (group, float(min(weight, MAX_FAVORITE_WEIGHT)))
    return pool


async def league_pool(session, last_season: int) -> dict[int, tuple[str, float]]:
    """Regulars from every team in the last POOL_SEASONS seasons:
    {person id: (group, weight)}, weighted by how many seasons they were a regular."""
    async def season(y: int, group: str):
        return group, await _get(
            session, f"/stats?stats=season&group={group}&season={y}&playerPool=ALL&sportId=1&limit=5000")

    seasons = range(last_season - POOL_SEASONS + 1, last_season + 1)
    results = await asyncio.gather(*(season(y, g) for y in seasons for g in ("hitting", "pitching")),
                                   return_exceptions=True)
    pool: dict[int, tuple[str, float]] = {}
    for res in results:
        if isinstance(res, BaseException):
            continue
        group, data = res
        for sp in (data.get("stats") or [{}])[0].get("splits", []):
            s = sp.get("stat", {})
            regular = (int(s.get("plateAppearances", 0) or 0) >= ANY_TEAM_MIN["plateAppearances"]
                       if group == "hitting" else
                       float(s.get("inningsPitched", 0) or 0) >= ANY_TEAM_MIN["inningsPitched"]
                       or int(s.get("gamesPitched", 0) or 0) >= ANY_TEAM_MIN["gamesPitched"])
            if regular:
                pid = sp["player"]["id"]
                g, w = pool.get(pid, (group, 0.0))
                pool[pid] = (g, w + 1)
    return pool


def weighted_order(ids: list[int], weights: dict[int, float], rng: random.Random) -> list[int]:
    """Random order where higher-weight ids tend to come first (weighted sampling without replacement)."""
    return sorted(ids, key=lambda i: rng.random() ** (1 / max(weights[i], 1e-9)), reverse=True)


async def fetch_player(session, pid: int, group: str, abbrevs: dict[int, str], favorite: str | None):
    """Return a player dict if their career makes a good chain, else None."""
    data = await _get(session, f"/people/{pid}?hydrate=stats(type=yearByYear,group={group},sportId=1)")
    person = data["people"][0]
    splits = (person.get("stats") or [{}])[0].get("splits", [])
    chain, years, games = build_chain(splits, abbrevs)
    if not qualifies(chain, games, group, favorite):
        return None
    pos = position(person.get("primaryPosition", {}).get("abbreviation", ""), splits, group)
    return {"id": pid, "name": person["fullName"], "chain": chain, "years": years, "pos": pos}


async def pick_players(session, pool: dict[int, tuple[str, float]], count: int, abbrevs: dict[int, str],
                       favorite: str | None, recent: set[int], rng: random.Random | None = None,
                       max_tries: int = 80) -> list[dict]:
    """Pick `count` qualifying players at random, avoiding recently used ones when possible."""
    rng = rng or random.Random()
    weights = {pid: w for pid, (_, w) in pool.items()}
    fresh = weighted_order([p for p in pool if p not in recent], weights, rng)
    stale = weighted_order([p for p in pool if p in recent], weights, rng)
    candidates = (fresh + stale)[:max_tries]
    chosen: list[dict] = []
    for i in range(0, len(candidates), 8):
        batch = candidates[i:i + 8]
        results = await asyncio.gather(
            *(fetch_player(session, pid, pool[pid][0], abbrevs, favorite) for pid in batch),
            return_exceptions=True)
        chosen += [r for r in results if isinstance(r, dict)]
        if len(chosen) >= count:
            break
    return chosen[:count]
