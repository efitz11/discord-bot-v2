import pytest
from unittest.mock import AsyncMock, MagicMock

from core.quiz import ParseError, Quiz, normalize, parse_list

NATS = """
2005: Ryan Zimmerman
2006: Chris Marrero
2009: Stephen Strasburg | Stras
2010: Bryce Harper
2011: Anthony Rendon
2019: Jackson Rutledge
2020: Cade Cavalli
"""


def make(text=NATS):
    return Quiz(title="t", slots=parse_list(text), starter_id=1)


def test_normalize_accents_and_punctuation():
    assert normalize("José  Peña Jr.") == "jose pena jr"
    assert normalize("D'Arnaud") == "darnaud"


def test_parse_labels_aliases_and_numbering():
    slots = parse_list("Juan Soto\n\n2009: Stephen Strasburg | Stras\nX\tTrea Turner")
    assert [s.label for s in slots] == ["1", "2009", "X"]
    assert slots[1].aliases == ["Stras"]
    assert slots[2].answer == "Trea Turner"


def test_parse_errors():
    with pytest.raises(ParseError):
        parse_list("   \n")
    with pytest.raises(ParseError):
        parse_list("2005:   ")


def test_full_name_last_name_alias_case_accents():
    q = make()
    assert q.guess("ryan zimmerman", 10) == [0]
    assert q.guess("HARPER", 11) == [3]
    assert q.guess("stras", 12) == [2]
    assert q.guess("Réndon", 13) == [4]
    assert q.guess("Harper", 14) == []          # already found
    assert q.filled[3] == 11


def test_typo_tolerance():
    q = make()
    assert q.guess("Strasberg", 1) == [2]
    assert q.guess("Rutledg", 1) == [5]
    assert q.guess("Ruth", 1) == []              # too short / not close


def test_duplicates_fill_every_slot():
    q = make("2019: Jackson Rutledge\n2020: Cade Cavalli\n2021: Jackson Rutledge")
    assert q.guess("Rutledge", 5) == [0, 2]
    assert q.leaderboard() == [(5, 1)]           # same player counts once


def test_shared_last_name_is_ambiguous_until_one_found():
    q = make("1: Will Smith\n2: Dominic Smith\n3: Juan Soto")
    assert q.guess("smith", 1) == []
    assert q.is_ambiguous("smith")
    assert q.guess("Will Smith", 1) == [0]
    assert q.guess("smith", 2) == [1]            # only one Smith left
    assert not q.is_ambiguous("smith")


def test_suffix_ignored():
    q = make("1: Ken Griffey Jr.\n2: Fernando Tatis Jr")
    assert q.guess("ken griffey", 1) == [0]
    assert q.guess("tatis jr", 1) == [1]


def test_render_and_roundtrip():
    q = make()
    q.guess("Harper", 42)
    q.board_message_id = 99
    text = q.render()
    assert "**Bryce Harper** — <@42>" in text
    assert "Zimmerman" not in text
    assert "❌ *Ryan Zimmerman*" in q.render(reveal=True)
    q2 = Quiz.from_dict(q.to_dict())
    assert q2.filled == {3: 42} and q2.board_message_id == 99
    assert q2.render() == text


def test_too_long_list_detected():
    q = make("\n".join(f"{i}: Player Number {i}" for i in range(200)))
    assert q.max_render_len() > 4096


# ── cog ─────────────────────────────────────────────

@pytest.fixture
def cog(tmp_path, monkeypatch):
    import cogs.quiz as cq
    monkeypatch.setattr(cq, "QUIZ_STATE_FILE", str(tmp_path / "quiz.json"))
    monkeypatch.setattr(cq, "BOARD_EDIT_DELAY", 0)
    bot = MagicMock()
    bot.get_channel.return_value.get_partial_message.return_value.edit = AsyncMock()
    c = cq.QuizCog(bot)
    c.quizzes[5] = make("1: Juan Soto\n2: Trea Turner")
    c.quizzes[5].board_message_id = 77
    return c


def _msg(content, channel_id=5, bot=False):
    m = MagicMock()
    m.content = content
    m.author.bot = bot
    m.author.id = 300
    m.channel.id = channel_id
    m.channel.send = AsyncMock()
    m.add_reaction = AsyncMock()
    return m


async def test_on_message_correct_and_wrong(cog):
    m = _msg("soto")
    await cog.on_message(m)
    m.add_reaction.assert_awaited_with("✅")
    assert cog.quizzes[5].filled == {0: 300}

    wrong = _msg("harper")
    await cog.on_message(wrong)
    wrong.add_reaction.assert_not_awaited()


async def test_on_message_ignores_bots_and_other_channels(cog):
    await cog.on_message(_msg("soto", bot=True))
    await cog.on_message(_msg("soto", channel_id=6))
    assert cog.quizzes[5].filled == {}


async def test_completing_quiz_posts_results_and_clears(cog):
    import cogs.quiz as cq
    await cog.on_message(_msg("soto"))
    last = _msg("Turner")
    await cog.on_message(last)
    last.channel.send.assert_awaited_once()
    assert "complete" in last.channel.send.call_args.args[0]
    assert 5 not in cog.quizzes
    edit = cog.bot.get_channel.return_value.get_partial_message.return_value.edit
    assert edit.await_args.kwargs["embed"].footer.text.startswith("2/2")
    # state persisted and reloads empty
    assert cq.QuizCog(MagicMock()).quizzes == {}


def test_full_name_inside_sentence_counts_last_name_does_not():
    q = make("3B · 000 HR: Ty Wigginton\nRF · 000 HR: Jayson Werth")
    assert q.guess("Is it fucking Ty Wigginton lol", 1) == [0]
    assert q.guess("i think it's werth", 1) == []
    assert q.guess("werth?", 1) == [1]
    assert q.guess("not tywigginton", 1) == []   # word boundaries respected
