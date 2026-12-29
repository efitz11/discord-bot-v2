import random
from unittest.mock import AsyncMock, MagicMock

import pytest

import cogs.quiz as cq
from core import player_quiz as pq
from core.quiz import Quiz, parse_list

ABBR = {120: "WSH", 143: "PHI"}


def split(pid, name, team: int | None = 120, league="NL", pos="RF", **stat):
    sp = {"player": {"id": pid, "fullName": name}, "league": {"name": league},
          "position": {"abbreviation": pos}, "numTeams": 1, "stat": {"age": 25, **stat}}
    if team:
        sp["team"] = {"id": team}
    return sp


def page(season, group, *splits):
    return season, group, {"stats": [{"splits": list(splits)}]}


def test_recognizability_prefers_stars_and_drops_obscure():
    assert pq.recognizability(2, 0) == 0                       # two qualified seasons, no All-Star: too obscure
    assert pq.recognizability(1, 1) > 0                        # one All-Star nod is enough
    assert pq.recognizability(10, 6) > 10 * pq.recognizability(3, 0)


def test_build_pool_counts_seasons_and_all_stars():
    pages = [page(y, "hitting", split(1, "Bryce Harper"), split(2, "Role Player")) for y in (2015, 2016)]
    pages.append(page(2019, "hitting", split(1, "Bryce Harper", team=143)))
    pool = pq.build_pool(pages, {(1, 2015), (1, 2017)}, ABBR)
    assert pool[2]["weight"] == 0                              # 2 qualified seasons, no All-Star
    assert pool[1]["weight"] == pq.recognizability(3, 2)       # 2017 nod counts though he didn't qualify
    assert [s["team"] for s in pool[1]["seasons"]] == ["WSH", "WSH", "PHI"]
    assert pool[1]["seasons"][0]["all_star"] and not pool[1]["seasons"][1]["all_star"]

    team = pq.build_pool(pages, {(1, 2015)}, ABBR, team_id=120)
    assert [s["season"] for s in team[1]["seasons"]] == [2015, 2016]   # PHI season not offered
    assert team[1]["weight"] == pq.recognizability(3, 1) * 2           # whole career + Nats tenure


def test_build_pool_traded_and_pitchers():
    sp = split(3, "Max Scherzer", team=None, pos="P", wins=10)
    sp["numTeams"] = 2
    pool = pq.build_pool([page(2021, "pitching", sp)], {(3, 2021)}, ABBR)
    s = pool[3]["seasons"][0]
    assert s["pos"] == "SP" and s["team"] == "" and s["num_teams"] == 2
    assert pq.make_slot(s).hint_levels() == ["2021 · NL", "SP · age 25", "2 teams", "M. S."]


def test_pick_prefers_fresh_and_skips_obscure():
    pool = {1: {"weight": 50.0, "seasons": [{"id": 1, "all_star": False}]},
            2: {"weight": 1.0, "seasons": [{"id": 2, "all_star": False}]},
            3: {"weight": 0.0, "seasons": [{"id": 3, "all_star": False}]}}
    rng = random.Random(0)
    assert pq.pick(pool, recent={1}, rng=rng)["id"] == 2
    assert pq.pick(pool, recent={1, 2}, rng=rng)["id"] in {1, 2}   # all used: fall back
    assert pq.pick({3: pool[3]}, recent=set()) is None


def test_last_complete_season():
    assert pq.last_complete_season(2026, 12) == 2026
    assert pq.last_complete_season(2027, 6) == 2026


def test_stat_line_and_guessing():
    line = pq.stat_line("hitting", {"gamesPlayed": 153, "avg": ".330", "homeRuns": 42})
    assert line.startswith("```") and ".330" in line and "42" in line
    s = {"name": "Bryce Harper", "season": 2015, "team": "WSH", "num_teams": 1, "league": "NL",
         "pos": "RF", "age": 22}
    q = Quiz(title="t", slots=[pq.make_slot(s)], starter_id=1, intro=line)
    assert q.slots[0].answer == "Bryce Harper (2015 WSH)"
    assert q.guess("harper", 7) == [0] and q.done
    assert Quiz.from_dict(q.to_dict()).intro == line


def test_multiple_hints_round_trip():
    slots = parse_list("1: Juan Soto ? 2019 ? LF ? WSH")
    assert slots[0].hint_levels() == ["2019", "LF", "WSH", "J. S."]
    assert parse_list(slots[0].to_line())[0].hint_levels() == slots[0].hint_levels()


# ── cog ─────────────────────────────────────────────

@pytest.fixture
def cog():
    bot = MagicMock()
    bot.favorite_team, bot.favorite_team_id = "WSH", 120
    bot.favorite_team_name, bot.favorite_team_full = "nationals", "Washington Nationals"
    bot.mlb_client.get_session = AsyncMock()
    return cq.QuizCog(bot)


async def test_quiz_player_command(cog, monkeypatch):
    pages = [page(y, "hitting", split(1, "Juan Soto", homeRuns=35)) for y in (2019, 2020, 2021)]
    fetch = AsyncMock(side_effect=lambda session, last, team_id: pq.build_pool(pages, set(), ABBR, team_id))
    monkeypatch.setattr(pq, "fetch_pool", fetch)

    inter = MagicMock()
    inter.channel_id = 5
    inter.user.id = 42
    inter.response.defer = AsyncMock()
    inter.followup.send = AsyncMock(return_value=MagicMock(id=99))
    await cog.quiz_player.callback(cog, inter, favorite_team=True)

    q = cog.quizzes[5]
    assert q.title == "Guess the hitter — Washington Nationals"
    assert q.board_message_id == 99 and "35" in q.intro
    assert "WSH" not in q.slots[0].hint_levels()               # team hint would give nothing away
    assert fetch.await_args.args[2] == 120
    assert "35" in inter.followup.send.await_args.kwargs["embed"].description
    assert cog._load_recent(cq.PLAYER_RECENT_FILE) == [1]
    assert q.guess("Soto", 1) == [0]

    del cog.quizzes[5]
    await cog.quiz_player.callback(cog, inter, favorite_team=False)
    assert cog.quizzes[5].title == "Guess the hitter"
    assert "WSH" in cog.quizzes[5].slots[0].hint_levels()

    del cog.quizzes[5]
    cog.bot.favorite_team_id = None                            # nothing configured: default-on means any team
    await cog.quiz_player.callback(cog, inter)
    assert cog.quizzes[5].title == "Guess the hitter" and fetch.await_args.args[2] is None


def test_team_option_named_after_favorite_team():
    bot = MagicMock()
    bot.favorite_team_name, bot.favorite_team_full = "red sox", "Boston Red Sox"
    opt = cq.QuizCog(bot).quiz_player.to_dict(MagicMock())["options"][0]
    assert opt["name"] == "red_sox" and "Boston Red Sox" in opt["description"]
    assert cq.QuizCog.quiz_player._params["favorite_team"].default is True
