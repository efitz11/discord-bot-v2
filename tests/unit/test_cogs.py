import io
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from core.mlb_client import (
    BatterVsPitcher, BoxScoreData, BullpenData, Game, PlayerGameStats, PlayerPercentiles, StandingsGroup,
)

TEAM_NAMES = {"WSH": "Washington Nationals", "ATL": "Atlanta Braves",
              "NYY": "New York Yankees", "BOS": "Boston Red Sox"}
NL_EAST = discord.app_commands.Choice(name="NL East", value="NL East")


# ── helpers ─────────────────────────────────────────

def sent(interaction):
    """(args, kwargs) of the last followup.send call."""
    return interaction.followup.send.call_args


def make_game(pk=745000, away="WSH", home="ATL", state="Final", last_play=""):
    g = MagicMock(spec=Game)
    g.game_pk = pk
    g.abstract_state = state
    g.status = "In Progress" if state == "Live" else state
    g.inning = 9
    g.away = MagicMock(abbreviation=away)
    g.away.name = TEAM_NAMES.get(away, away)       # `name` is a MagicMock ctor kwarg, so set it after
    g.home = MagicMock(abbreviation=home)
    g.home.name = TEAM_NAMES.get(home, home)
    g.format_score_line.return_value = f"{away} 4 @ {home} 2 ({state})"
    g.format_last_play.return_value = last_play
    return g


def make_percentiles(name="Juan Soto", team="NYY", player_id=None, percentiles=()):
    p = MagicMock(spec=PlayerPercentiles)
    p.player_name = name
    p.team_abbrev = team
    p.stat_type = "Batter"
    p.year = "2026"
    p.player_id = player_id
    p.percentiles = list(percentiles)
    return p


def make_line_stats(name, pid, team, opp, batting=None, pitching=None, headshot_url=None, block=""):
    s = MagicMock(spec=PlayerGameStats)
    s.player_name = name
    s.player_id = pid
    s.date = "2026-05-23"
    s.team_abbrev = team
    s.opp_abbrev = opp
    s.is_home = True
    s.headshot_url = headshot_url
    s.batting_stats = batting
    s.pitching_stats = pitching
    s.info_message = None
    s.format_discord_code_block.return_value = block
    return s


# ── /line ───────────────────────────────────────────

async def test_line_command_batting(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_player_game_stats.return_value = [make_line_stats(
        "Fernando Tatis Jr.", 665489, "SD", "WSH",
        batting={"AB": 3, "R": 2, "H": 2, "HR": 1, "RBI": 3},
        headshot_url="https://headshots.mlb.com/665489.png",
        block="AB  R  H HR RBI\n3  2  2  1   3")]

    await cog.line.callback(cog, interaction, player="665489", date="today")

    interaction.response.defer.assert_called_once()
    mock_bot.mlb_client.get_player_game_stats.assert_called_once()
    _, kwargs = sent(interaction)
    assert "view" in kwargs                                # batted → PlayerAbsView button
    embed = kwargs["embed"]
    assert embed.title == "Fernando Tatis Jr. (SD) 2026-05-23 vs WSH"
    assert "AB  R  H HR RBI" in embed.description
    assert embed.thumbnail.url == "https://headshots.mlb.com/665489.png"


async def test_line_command_pitcher_only(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_player_game_stats.return_value = [make_line_stats(
        "Gerrit Cole", 543037, "NYY", "BOS",
        pitching={"IP": "6.0", "H": 3, "R": 1, "ER": 1, "BB": 1, "SO": 8},
        block="IP   H  R ER BB SO\n6.0  3  1  1  1  8")]

    await cog.line.callback(cog, interaction, player="543037", date="today")

    _, kwargs = sent(interaction)
    assert "view" not in kwargs                            # pitcher-only: no PlayerAbsView button
    assert "Gerrit Cole" in kwargs["embed"].title
    assert "IP   H  R ER" in kwargs["embed"].description


# ── /savant percentiles ─────────────────────────────

async def test_percentiles_command(cog, mock_bot, interaction):
    p = make_percentiles()
    mock_bot.mlb_client.get_player_percentiles.return_value = p

    await cog.percentiles.callback(cog, interaction, player="665742", year="2026")

    interaction.response.defer.assert_called_once()
    mock_bot.mlb_client.get_player_percentiles.assert_called_once_with("665742", year="2026")
    p.apply_to_embed.assert_called_once()
    assert sent(interaction).kwargs["embed"].title == "2026 Batter Percentiles — Juan Soto (NYY)"


async def test_percentiles_command_image(cog, mock_bot, interaction):
    p = make_percentiles(percentiles=[{"stat": "xwoba", "value": 98, "raw": ".420"},
                                      {"stat": "some_new_stat", "value": 40, "raw": "1.0"}])
    mock_bot.mlb_client.get_player_percentiles.return_value = p

    with patch("cogs.mlb.generate_player_percentiles_image", return_value=io.BytesIO(b"png")) as gen:
        await cog.percentiles.callback(cog, interaction, player="Juan Soto", year="2026", image=True)

    sections = gen.call_args.args[2]
    assert [name for name, _ in sections] == ["Batting", "Other"]
    assert sections[0][1] == [("xwOBA", 98, ".420")]
    p.apply_to_embed.assert_not_called()
    assert sent(interaction).kwargs["file"].filename == "percentiles.png"


async def test_compare_percentiles_command(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_player_percentiles.side_effect = [
        make_percentiles("Juan Soto", player_id=665742, percentiles=[{"stat": "xwoba", "value": 98, "raw": 0.420}]),
        make_percentiles("Aaron Judge", player_id=592450, percentiles=[{"stat": "xwoba", "value": 99, "raw": 0.435}]),
    ]

    def headshot_get(url):
        resp = MagicMock(status=200, read=AsyncMock(return_value=url.rsplit("/", 1)[-1].encode()))
        return MagicMock(__aenter__=AsyncMock(return_value=resp), __aexit__=AsyncMock(return_value=False))

    session = MagicMock()
    session.get.side_effect = headshot_get
    mock_bot.mlb_client.get_session = AsyncMock(return_value=session)

    with patch("cogs.mlb.generate_compare_percentiles_image", return_value=io.BytesIO(b"png")) as gen:
        await cog.compare_percentiles.callback(cog, interaction, player1="Juan Soto", player2="Aaron Judge", year="2026")

    assert mock_bot.mlb_client.get_player_percentiles.call_count == 2
    assert gen.call_args.kwargs["p1_headshot"] == b"665742@3x.jpg"
    assert gen.call_args.kwargs["p2_headshot"] == b"592450@3x.jpg"
    _, kwargs = sent(interaction)
    assert "embed" in kwargs
    assert isinstance(kwargs["file"], discord.File)
    assert kwargs["file"].filename == "percentile_comparison.png"


async def test_compare_percentiles_no_data_p1(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_player_percentiles.side_effect = [None, MagicMock()]

    await cog.compare_percentiles.callback(cog, interaction, player1="nobody", player2="Judge", year=None)

    msg = sent(interaction).args[0]
    assert "No Savant data found" in msg and "nobody" in msg


# ── other team commands ─────────────────────────────

async def test_bullpen_command(cog, mock_bot, interaction):
    bd = MagicMock(spec=BullpenData)
    bd.team_name = "Washington Nationals"
    bd.format_table.return_value = "Kyle Finnegan: Fresh\nJake Irvin: SP"
    mock_bot.mlb_client.get_bullpen.return_value = bd

    await cog.bullpen.callback(cog, interaction, team="nats")

    mock_bot.mlb_client.get_bullpen.assert_called_once_with(team_query="nats")
    embed = sent(interaction).kwargs["embed"]
    assert embed.title == "Washington Nationals Bullpen Availability"
    assert "Kyle Finnegan: Fresh" in embed.description


async def test_standings_command(cog, mock_bot, interaction):
    group = MagicMock(spec=StandingsGroup)
    group.title = "NL East"
    group.format_discord_code_block.return_value = "WSH  10  5  .667"
    mock_bot.mlb_client.get_standings.return_value = [group]

    await cog.standings.callback(cog, interaction, query=NL_EAST)

    mock_bot.mlb_client.get_standings.assert_called_once_with("NL East")
    embeds = sent(interaction).kwargs["embeds"]
    assert len(embeds) == 1
    assert embeds[0].title == "NL East"
    assert "WSH  10  5  .667" in embeds[0].description


async def test_box_score_command(cog, mock_bot, interaction):
    box = MagicMock(spec=BoxScoreData)
    box.title = "Washington Nationals 4, Atlanta Braves 2"
    box.team_name = "Washington Nationals"
    box.team_abbrev = "WSH"
    box.format_batting.return_value = "Tatis Jr. RF  4  1  2  2  0  1"
    box.format_pitching.return_value = "Finnegan S  1.0  0  0  0  0  1"
    box.team_notes = None
    box.game_info = None
    mock_bot.mlb_client.get_box_score.return_value = box

    await cog.box_score.callback(cog, interaction, team="nats")

    mock_bot.mlb_client.get_box_score.assert_called_once_with(team_query="nats", date=None)
    embed = sent(interaction).kwargs["embed"]
    assert embed.title == "Washington Nationals 4, Atlanta Braves 2"
    assert "Tatis Jr." in embed.description


async def test_matchup_command(cog, mock_bot, interaction):
    m = MagicMock(spec=BatterVsPitcher, batter_name="Fernando Tatis Jr.", pa=10, avg=".300", ops=".950",
                  hr=2, so=1, h=3, d=1, t=0, bb=1, hbp=0)
    mock_bot.mlb_client.get_matchup.return_value = {"pitcher": "Gerrit Cole", "matchups": [m]}

    await cog.matchup.callback(cog, interaction, team="nats", pitcher="Cole")

    mock_bot.mlb_client.get_matchup.assert_called_once_with("nats", "Cole")
    embed = sent(interaction).kwargs["embed"]
    assert embed.title == "⚔️ Matchup: NATS vs Gerrit Cole"
    assert "Fernando Tatis" in embed.description


# ── /score ──────────────────────────────────────────

async def test_score_command_single(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [make_game(state="Live", last_play="Tatis Jr. struck out.")]
    mock_bot.mlb_client.get_game_top_performers = AsyncMock(return_value=None)

    await cog.score.callback(cog, interaction, team="nats", date=None, live=False, division=None)

    mock_bot.mlb_client.get_todays_games.assert_called_once_with(team_query="nats", date=None)
    embed = sent(interaction).kwargs["embed"]
    assert "Washington Nationals @ Atlanta Braves" in embed.title
    assert "In Progress" in embed.title
    assert "WSH 4 @ ATL 2 (Live)" in embed.description
    assert "Tatis Jr. struck out." in embed.description


async def test_score_command_single_with_performers(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [make_game()]
    mock_bot.mlb_client.get_game_top_performers = AsyncMock(return_value={
        "hitters": [
            {"name": "Fernando Tatis Jr.", "team": "WSH", "score": 7.5, "summary": "2-4, 1 HR, 3 RBI, 2 R"},
            {"name": "Marcell Ozuna", "team": "ATL", "score": 4.0, "summary": "2-3, 1 2B, 2 RBI"},
        ],
        "pitchers": [{"name": "MacKenzie Gore", "team": "WSH", "score": 72, "summary": "7.0 IP, 1 ER, 8 K, 1 BB"}],
    })

    await cog.score.callback(cog, interaction, team="nats", date=None, live=False, division=None)

    mock_bot.mlb_client.get_game_top_performers.assert_called_once_with(745000, "WSH", "ATL")
    desc = sent(interaction).kwargs["embed"].description
    for text in ("Top Performers", "Fernando Tatis Jr.", "2-4, 1 HR, 3 RBI", "MacKenzie Gore", "GS: 72"):
        assert text in desc


async def test_score_command_all(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [
        make_game(745000, "WSH", "ATL"), make_game(745001, "NYY", "BOS", state="Live")]

    await cog.score.callback(cog, interaction, team="all", date=None, live=False, division=None)

    mock_bot.mlb_client.get_todays_games.assert_called_once_with(team_query=None, date=None)
    embeds = sent(interaction).kwargs["embeds"]
    assert len(embeds) == 1 and embeds[0].title == "MLB Scores"
    assert len(embeds[0].fields) == 2
    assert "WSH @ ATL" in embeds[0].fields[0].name
    assert "NYY @ BOS" in embeds[0].fields[1].name


async def test_score_command_live_filter(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [
        make_game(745001, "NYY", "BOS", state="Live"), make_game(745000, "WSH", "ATL")]
    mock_bot.mlb_client.get_game_top_performers = AsyncMock(return_value=None)

    await cog.score.callback(cog, interaction, team="all", date=None, live=True, division=None)

    # One live game after filtering → single-game embed path
    assert "New York Yankees @ Boston Red Sox" in sent(interaction).kwargs["embed"].title


async def test_score_command_live_no_games(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [make_game()]

    await cog.score.callback(cog, interaction, team="all", date=None, live=True, division=None)

    assert sent(interaction).args[0] == "No live games right now."


async def test_score_command_doubleheader_performers(cog, mock_bot, interaction):
    mock_bot.mlb_client.get_todays_games.return_value = [make_game(745000), make_game(745001)]
    mock_bot.mlb_client.get_game_top_performers = AsyncMock(side_effect=[
        {"hitters": [{"name": "Tatis Jr.", "team": "WSH", "score": 6.0, "summary": "2-4, 1 HR, 2 RBI"}], "pitchers": []},
        {"hitters": [{"name": "Ozzie Albies", "team": "ATL", "score": 5.0, "summary": "3-4, 1 2B, 1 RBI"}], "pitchers": []},
    ])

    await cog.score.callback(cog, interaction, team="nats", date=None, live=False, division=None)

    assert mock_bot.mlb_client.get_game_top_performers.call_count == 2
    fields = sent(interaction).kwargs["embeds"][0].fields
    assert len(fields) == 2
    assert "Top Performers" in fields[0].value and "Tatis Jr." in fields[0].value
    assert "Top Performers" in fields[1].value and "Ozzie Albies" in fields[1].value


# ── None / empty return paths ───────────────────────

@pytest.mark.parametrize("command, client_method, empty, kwargs, message", [
    ("line", "get_player_game_stats", [], {"player": "nobody", "date": None}, "Could not find stats"),
    ("percentiles", "get_player_percentiles", None, {"player": "nobody", "year": None}, "No savant data found"),
    ("bullpen", "get_bullpen", None, {"team": "xyz"}, "Could not find bullpen data"),
    ("standings", "get_standings", [], {"query": NL_EAST}, "Could not find matching standings"),
    ("box_score", "get_box_score", None, {"team": "xyz"}, "Could not find a game"),
    ("matchup", "get_matchup", None, {"team": "nats", "pitcher": "Nobody"}, "No career matchup data found"),
], ids=["line", "percentiles", "bullpen", "standings", "box_score", "matchup"])
async def test_command_no_data(cog, mock_bot, interaction, command, client_method, empty, kwargs, message):
    getattr(mock_bot.mlb_client, client_method).return_value = empty

    await getattr(cog, command).callback(cog, interaction, **kwargs)

    assert message in sent(interaction).args[0]
