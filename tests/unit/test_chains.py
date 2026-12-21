import random
from unittest.mock import AsyncMock, MagicMock

import pytest

from core import chains

ABBR = {120: "WSH", 146: "MIA", 133: "ATH", 109: "AZ", 108: "LAA", 147: "NYY"}


def split(season, team_id=None, games=10):
    s = {"season": str(season), "stat": {"gamesPlayed": games}}
    if team_id:
        s["team"] = {"id": team_id}
    return s


def test_build_chain_collapses_repeats_and_uses_era_names():
    splits = [split(2003, 120), split(2004, 120), split(2005, 120), split(2006, 146),
              split(2006), split(2006, 133), split(2012, 146), split(2025, 133), split(2026, 109)]
    chain, years, games = chains.build_chain(splits, ABBR)
    assert chain == ["MON", "WSH", "FLA", "OAK", "MIA", "ATH", "ARI"]
    assert years["WSH"] == [2005] and years["MON"] == [2003, 2004]
    assert games == 80                       # season-total row (no team) not double counted


def test_format_years_and_span():
    assert chains.format_years([2019, 2012, 2013, 2020]) == "2012–13, 2019–20"
    assert chains.format_years([2016]) == "2016"
    assert chains.career_span(2007, 2021) == "2007–21"
    assert chains.career_span(1999, 2012) == "1999–2012"


def test_make_slots_orders_by_length_and_hints():
    players = [
        {"id": 1, "name": "Long Guy", "chain": ["A", "WSH", "B", "C", "D"], "years": {"A": [2010], "WSH": [2011, 2012], "B": [2013], "C": [2014], "D": [2015]}, "pos": "P"},
        {"id": 2, "name": "Short Guy", "chain": ["A", "B", "C", "D"], "years": {"A": [2001], "B": [2002], "C": [2003], "D": [2009]}, "pos": "SS"},
    ]
    fav = chains.make_slots(players, "WSH")
    assert fav[0].label == "1 · A → B → C → D" and fav[0].answer == "Short Guy"
    assert fav[0].hint == "SS · 2001–09"     # never with WSH → career span
    assert fav[1].hint == "2011–12 · P"      # Nats years + position
    anyteam = chains.make_slots(players, None)
    assert anyteam[1].hint == "P · 2010–15"


def test_qualifies():
    assert not chains.qualifies(["A", "B", "WSH"], 999, "hitting", "WSH")
    assert not chains.qualifies(["A", "B", "C", "D"], 999, "hitting", "WSH")     # never on favorite
    assert not chains.qualifies(["A", "B", "C", "WSH"], 100, "hitting", "WSH")   # too few games
    assert chains.qualifies(["A", "B", "C", "WSH"], 300, "hitting", "WSH")
    assert not chains.qualifies(["A", "B", "C", "D"], 500, "hitting", None)
    assert chains.qualifies(["A", "B", "C", "D"], 700, "hitting", None)


async def test_pick_players_prefers_fresh(monkeypatch):
    async def fake_fetch(session, pid, group, abbrevs, favorite):
        return {"id": pid}
    monkeypatch.setattr(chains, "fetch_player", fake_fetch)
    pool = {i: ("hitting", 1.0) for i in range(10)}
    got = await chains.pick_players(None, pool, 3, ABBR, "WSH", recent=set(range(7)), rng=random.Random(0))
    assert {p["id"] for p in got} == {7, 8, 9}
    got = await chains.pick_players(None, pool, 5, ABBR, "WSH", recent=set(range(7)), rng=random.Random(0))
    assert len(got) == 5                     # falls back to recent ones when fresh run out


# ── cog ─────────────────────────────────────────────

@pytest.fixture
def cog():
    import cogs.quiz as cq
    bot = MagicMock()
    bot.favorite_team, bot.favorite_team_id, bot.favorite_team_full = "WSH", 120, "Washington Nationals"
    bot.mlb_client.get_session = AsyncMock()
    return cq.QuizCog(bot)


async def test_quiz_chains_command(cog, monkeypatch):
    players = [{"id": i, "name": f"Player {n}", "chain": ["A", "B", "C", "WSH"][:4] + ["X"] * i,
                "years": {"WSH": [2019]}, "pos": "P"} for i, n in enumerate("ABCDE")]
    monkeypatch.setattr(chains, "team_abbrevs", AsyncMock(return_value=ABBR))
    monkeypatch.setattr(chains, "favorite_pool", AsyncMock(return_value={i: ("hitting", 1.0) for i in range(5)}))
    pick = AsyncMock(return_value=players)
    monkeypatch.setattr(chains, "pick_players", pick)

    inter = MagicMock()
    inter.channel_id = 5
    inter.user.id = 42
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock(return_value=MagicMock(id=99))
    await cog.quiz_chains.callback(cog, inter, count=5, any_team=False)

    q = cog.quizzes[5]
    assert q.targeted and q.board_message_id == 99 and q.title == "Career chains — Washington Nationals"
    assert q.guess("1 Player A", 1) == [0]
    assert cog._recent_chain_players() == [0, 1, 2, 3, 4]

    del cog.quizzes[5]
    await cog.quiz_chains.callback(cog, inter, count=5, any_team=False)
    assert pick.await_args.args[5] == {0, 1, 2, 3, 4}          # recent players passed to picker


def test_position_splits_pitchers():
    sp = [{"team": {"id": 1}, "stat": {"gamesPitched": 30, "gamesStarted": 30}},
          {"stat": {"gamesPitched": 99, "gamesStarted": 0}},          # season-total row ignored
          {"team": {"id": 2}, "stat": {"gamesPitched": 20, "gamesStarted": 0}}]
    assert chains.position("P", sp, "pitching") == "SP"
    rp = [{"team": {"id": 1}, "stat": {"gamesPitched": 60, "gamesStarted": 2}}]
    assert chains.position("P", rp, "pitching") == "RP"
    assert chains.position("LF", rp, "hitting") == "LF"


def test_weighted_order_prefers_heavy():
    rng = random.Random(0)
    weights = {1: 300.0, 2: 20.0}
    firsts = [chains.weighted_order([1, 2], weights, rng)[0] for _ in range(1000)]
    assert firsts.count(1) > 900
