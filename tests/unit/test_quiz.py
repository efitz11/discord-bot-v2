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
def cog(monkeypatch):
    import cogs.quiz as cq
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


async def test_completing_quiz_reposts_board_then_results(cog):
    import cogs.quiz as cq
    await cog.on_message(_msg("soto"))
    last = _msg("Turner")
    last.channel.get_partial_message.return_value.edit = AsyncMock()
    last.channel.send.return_value.jump_url = "https://discord.com/channels/1/5/88"
    await cog.on_message(last)

    sends = last.channel.send.await_args_list
    assert len(sends) == 2
    assert sends[0].kwargs["embed"].footer.text.startswith("2/2")      # final board first
    assert "complete" in sends[1].args[0]                               # then medals
    last.channel.get_partial_message.assert_called_with(77)
    last.channel.get_partial_message.return_value.edit.assert_awaited_with(
        content="⬇️ [Final board below](https://discord.com/channels/1/5/88)", embed=None, view=None)
    assert 5 not in cog.quizzes
    assert cq.QuizCog(MagicMock()).quizzes == {}


async def test_quiz_end_reveals_missed_answers(cog):
    cog.quizzes[5].starter_id = 300
    await cog.on_message(_msg("soto"))
    inter = MagicMock()
    inter.channel_id = 5
    inter.user.id = 300
    inter.channel.id = 5
    inter.channel.send = AsyncMock()
    inter.channel.get_partial_message.return_value.edit = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.original_response = AsyncMock(return_value=MagicMock(jump_url="https://discord.com/channels/1/5/90"))
    await cog.quiz_end.callback(cog, inter)

    board = inter.response.send_message.await_args.kwargs["embed"]
    assert "❌ *Trea Turner*" in board.description
    assert "ended" in inter.channel.send.await_args.args[0]
    inter.channel.get_partial_message.return_value.edit.assert_awaited_with(
        content="⬇️ [Final board below](https://discord.com/channels/1/5/90)", embed=None, view=None)
    assert 5 not in cog.quizzes


def test_full_name_inside_sentence_counts():
    q = make("3B · 000 HR: Ty Wigginton\nRF · 000 HR: Jayson Werth")
    assert q.guess("Is it fucking Ty Wigginton lol", 1) == [0]
    assert q.guess("werth?", 1) == [1]
    assert q.guess("not tywigginton", 1) == []   # word boundaries respected


# ── hints ───────────────────────────────────────────

HR_K = """2015 · 47 HR · 208 K: Chris Davis ? BAL
2016 · 41 HR · 206 K: Chris Carter ? MIL
2022 · 46 HR · 200 K: Kyle Schwarber ? PHI"""


def test_parse_hint_and_levels():
    slots = parse_list("1: Ken Griffey Jr. | Junior ? SEA\n2: Juan Soto")
    assert slots[0].hint == "SEA" and slots[0].aliases == ["Junior"]
    assert slots[0].hint_levels() == ["SEA", "K. G."]
    assert slots[1].hint_levels() == ["J. S."]          # no custom hint → initials only


def test_give_hint_random_spreads_then_deepens():
    import random
    q = make(HR_K)
    rng = random.Random(0)
    first = {q.give_hint(rng=rng) for _ in range(3)}
    assert first == {0, 1, 2}                           # every slot gets a 1st hint before any 2nd
    assert all(v == 1 for v in q.hints.values())
    for _ in range(3):
        q.give_hint(rng=rng)
    assert q.give_hint(rng=rng) is None                 # all hints used
    assert "💡 BAL · C. D." in q.render()


def test_hint_specific_slot_and_solved_slot():
    q = make(HR_K)
    q.guess("Davis", 1)
    assert q.give_hint(0) is None                       # solved
    assert q.give_hint(1) == 1
    assert q.shown_hints(1) == "MIL"
    assert "MIL" not in q.render().splitlines()[0]
    q2 = Quiz.from_dict(q.to_dict())
    assert q2.hints == {1: 1} and q2.slots[1].hint == "MIL"


def test_old_state_without_hints_loads():
    d = make().to_dict()
    del d["hints"]
    for s in d["slots"]:
        del s["hint"]
    assert Quiz.from_dict(d).hints == {}


async def test_quiz_hint_command(cog):
    inter = MagicMock()
    inter.channel_id = 5
    inter.response.send_message = AsyncMock()
    await cog.quiz_hint.callback(cog, inter, slot="#1")
    assert "T. T." in inter.response.send_message.await_args.args[0]
    choices = await cog.quiz_hint_autocomplete(inter, "")
    assert [c.value for c in choices] == ["#0"]          # slot 1 has no hints left
    await cog.quiz_hint.callback(cog, inter, slot="#1")
    assert inter.response.send_message.await_args.kwargs.get("ephemeral")   # no hints left


def test_last_name_inside_sentence(monkeypatch):
    import core.quiz as cq
    monkeypatch.setattr(cq, "_common_words", {"wood", "call", "young", "did", "is", "it"})
    q = make("2007: Jesus Flores\n2024: James Wood\n2022: Alex Call\n2025: Jacob Young\n2019: Victor Robles")
    assert q.guess("Did Flores debut in 09?", 1) == [0]
    assert q.guess("knock on wood", 1) == []          # common word, lowercase
    assert q.guess("Young guys are clutch", 1) == []  # capitalized only because it starts the sentence
    assert q.guess("is it Wood?", 2) == [1]           # capitalized mid-sentence
    assert q.guess("maybe robles lol", 3) == [4]      # uncommon surname, any case
    assert q.guess("I'll Call it", 3) == [2]          # capitalized mid-sentence counts (accepted tradeoff)


def test_last_name_in_sentence_skips_shared_open_surname(monkeypatch):
    import core.quiz as cq
    monkeypatch.setattr(cq, "_common_words", set())
    q = make("1: Will Smith\n2: Dominic Smith\n3: Juan Soto")
    assert q.guess("is it smith", 1) == []
    assert q.guess("maybe Smith or Soto", 1) == [2]


def test_no_dictionary_treats_words_as_common(monkeypatch):
    import core.quiz as cq
    monkeypatch.setattr(cq, "_common_words", set())   # dictionary missing
    q = make("1: Jesus Flores")
    assert q.guess("did flores debut", 1) == []
    assert q.guess("did Flores debut", 1) == [0]


def test_single_word_surname_always_counts_even_if_common_word(monkeypatch):
    import core.quiz as cq
    monkeypatch.setattr(cq, "_common_words", {"wood", "young", "call"})
    for guess in ("Wood", "wood", "Wood?", "WOOD"):
        q = make("2024: James Wood")
        assert q.guess(guess, 1) == [0], guess


# ── targeted mode ───────────────────────────────────

TARGETED = """2015 · 42 HR: Bryce Harper
2016 · 24 HR: Bryce Harper
2017 · 29 HR: Bryce Harper | Bryce
2024 · 05 HR: James Wood
C · 287 HR: Wilson Ramos"""


def make_targeted(text=TARGETED):
    return Quiz(title="t", slots=parse_list(text), starter_id=1, targeted=True)


def test_targeted_requires_slot():
    q = make_targeted()
    assert q.guess("Harper", 1) == []                  # bare name doesn't count
    assert q.guess("Bryce Harper", 1) == []
    assert q.guess("2015 Harper", 1) == [0]            # only that slot
    assert q.guess("Harper 2016", 2) == [1]            # either order
    assert q.guess("2017: bryce", 2) == [2]            # alias + colon
    assert q.guess("2015 Harper", 3) == []             # already filled
    assert q.guess("2024 Ramos", 3) == []              # wrong slot
    assert q.guess("c ramos", 3) == [4]                # position labels, any case
    assert q.guess("2024 wood", 3) == [3]              # common-word surname alone with slot
    assert q.leaderboard() == [(2, 2), (3, 2), (1, 1)]   # each slot counts separately


def test_targeted_typos_and_roundtrip():
    q = make_targeted()
    assert q.guess("2015 Harpr", 1) == [0]
    q2 = Quiz.from_dict(q.to_dict())
    assert q2.targeted and q2.guess("2015 Harper", 1) == []
    assert not Quiz.from_dict(make().to_dict()).targeted


def test_targeted_shared_label_and_ambiguity():
    q = make_targeted("2009: Nyjer Morgan\n2009: Ian Desmond\n2010: Will Smith\n2010: Dominic Smith")
    assert q.guess("2009 Desmond", 1) == [1]
    assert q.is_ambiguous("2010 smith")
    assert q.guess("2010 smith", 1) == []
    assert q.guess("2010 Will Smith", 1) == [2]


def test_parenthetical_in_answer_is_display_only():
    q = make("C · 4.3 WAR: Wilson Ramos (2011) ? 2011")
    assert q.slots[0].hint_levels() == ["2011", "W. R."]
    assert q.guess("Ramos", 1) == [0]
    assert "**Wilson Ramos (2011)**" in q.render()


def test_targeted_requires_position_year_and_name():
    q = make_targeted("CF · 4.4 WAR: Bryce Harper (2012) ? 2012\nRF · 9.3 WAR: Bryce Harper (2015) ? 2015\n"
                      "SP · 7.5 WAR: Max Scherzer (2018) ? 2018\nRP · 1.9 WAR: Sean Doolittle (2018) ? 2018")
    assert q.guess("RF Harper", 1) == []               # year missing
    assert q.guess("2015 Harper", 1) == []             # position missing
    assert q.guess("RF 2012 Harper", 1) == []          # wrong year
    assert q.guess("RF 2015 Harper", 1) == [1]
    assert q.guess("cf bryce harper 2012", 1) == [0]   # any order
    assert q.guess("RP 2018 Doolittle", 1) == [3]
    assert q.guess("SP Scherzer (2018)", 1) == [2]


def test_long_labels_not_padded():
    q = make("1 · ARI → MIL → BAL → COL → SF → WSH → X → Y → Z: Gerardo Parra\n2 · OAK → WSH: Kurt Suzuki")
    lines = q.render().splitlines()
    assert lines[2] == "`2 · OAK → WSH`"                     # no padding
    assert lines[3].startswith("↳ ` ____")
    assert q.max_render_len() >= len(q.render(reveal=True))
    short = make().render().splitlines()[0]
    assert short.startswith("`2005` ")                       # short labels unchanged


def test_either_or_answer():
    q = make("TOR · 2023 INF / 2013 RP · 0.7: Whit Merrifield / Steve Delabar\nNYY · 2014 INF · -0.7: Derek Jeter")
    assert q.slots[0].hint_levels() == ["W. M. / S. D."]
    for guess in ("Delabar", "Whit Merrifield", "merrifield", "is it Steve Delabar", "Delabarr"):
        q2 = make("TOR: Whit Merrifield / Steve Delabar")
        assert q2.guess(guess, 1) == [0], guess
    assert q.guess("Steve", 1) == []
    assert q.guess("Delabar", 1) == [0]
    assert "**Whit Merrifield / Steve Delabar**" in q.render()


def test_to_text_roundtrip():
    text = "2009: Stephen Strasburg | Stras ? SDSU\n2010: Bryce Harper"
    q = make(text)
    assert q.to_text() == "2009: Stephen Strasburg | Stras ? SDSU\n2010: Bryce Harper"
    assert [s.to_line() for s in parse_list(q.to_text())] == q.to_text().splitlines()


def test_replace_slots_keeps_progress_and_hints():
    q = make("PHI · 1097: Aaron Nola\nATL · 436: Charlie Morton\nWSH · 914: Stephen Strasburg")
    q.guess("Nola", 7)
    q.give_hint(2)                                   # initials shown for Strasburg
    q.replace_slots(parse_list(
        "PHI · 1097: Aaron Nola ? 2015–26\nATL · 436: Charlie Morton ? 2008–25\n"
        "WSH · 914: Stephen Strasburg | Stras ? 2010–22\nNYM · 901: Jacob deGrom ? 2014–26"))
    assert q.filled == {0: 7}
    assert q.hints == {2: 2}                         # initials still visible (years too)
    assert q.slots[1].hint_levels() == ["2008–25", "C. M."] and 1 not in q.hints
    assert q.guess("Stras", 1) == [2]


def test_replace_slots_duplicates_match_by_label():
    q = make("BOS: Mike Napoli\nCLE: Mike Napoli\nHOU: Chris Carter")
    q.filled = {1: 5}
    q.replace_slots(parse_list("CLE: Mike Napoli\nBOS: Mike Napoli\nHOU: Chris Carter"))
    assert q.filled == {0: 5}


async def test_quiz_edit_flow(cog):
    cog.quizzes[5].starter_id = 300
    await cog.on_message(_msg("soto"))
    inter = MagicMock()
    inter.channel_id = 5
    inter.user.id = 300
    inter.response.send_modal = AsyncMock()
    inter.response.send_message = AsyncMock()
    await cog.quiz_edit.callback(cog, inter)
    modal = inter.response.send_modal.await_args.args[0]
    assert modal.answers.default == "1: Juan Soto\n2: Trea Turner"
    await cog.apply_edit(inter, "New title", "1: Juan Soto ? SD\n2: Trea Turner ? LAD")
    q = cog.quizzes[5]
    assert q.title == "New title" and q.filled == {0: 300} and q.slots[1].hint == "LAD"
    assert "updated" in inter.response.send_message.await_args.args[0]

    other = MagicMock()
    other.channel_id = 5
    other.user.id = 999
    other.permissions.manage_messages = False
    other.response.send_message = AsyncMock()
    await cog.quiz_edit.callback(cog, other)
    assert other.response.send_message.await_args.kwargs.get("ephemeral")


def test_quoted_answer_matches_whole_title_only():
    q = make('#1 · Whitney Houston: "I Will Always Love You"\n#10 · Mary J. Blige: "Real Love"\n'
             '#4 · Boyz II Men: "In The Still Of The Nite" | In the Still of the Night')
    assert q.guess("you", 1) == [] and q.guess("love", 1) == []
    assert q.guess("i will always love you", 1) == [0]
    assert q.guess("is it Real Love?", 1) == [1]
    assert q.guess("in the still of the night", 1) == [2]
    assert q.slots[0].hint_levels() == ["I. W. A. L. Y."]
    assert '**"I Will Always Love You"**' in q.render()


def _board_interaction(channel_id=5):
    inter = MagicMock()
    inter.channel_id = channel_id
    inter.channel.send = AsyncMock(return_value=MagicMock(id=99, jump_url="https://discord.com/channels/1/5/99"))
    inter.channel.get_partial_message.return_value.edit = AsyncMock()
    inter.response.send_message = AsyncMock()
    inter.response.defer = AsyncMock()
    return inter


async def test_board_button_reposts_board_with_button(cog):
    import cogs.quiz as cq
    inter = _board_interaction()
    await cog.repost_board(inter, via_button=True)

    inter.response.defer.assert_awaited_once()
    sent = inter.channel.send.await_args.kwargs
    assert isinstance(sent["view"], cq.BoardView)
    assert sent["embed"].title == cog.quizzes[5].title
    assert cog.quizzes[5].board_message_id == 99
    inter.channel.get_partial_message.assert_called_with(77)
    inter.channel.get_partial_message.return_value.edit.assert_awaited_with(
        content="⬇️ [Board moved down](https://discord.com/channels/1/5/99)", embed=None, view=None)


async def test_board_button_without_quiz_is_ephemeral(cog):
    inter = _board_interaction(channel_id=6)
    await cog.repost_board(inter, via_button=True)
    assert inter.response.send_message.await_args.kwargs["ephemeral"] is True
    inter.channel.send.assert_not_awaited()


async def test_board_view_is_persistent(cog):
    import cogs.quiz as cq
    view = cq.BoardView(cog)
    assert view.timeout is None and view.is_persistent()
    await cog.cog_load()
    cog.bot.add_view.assert_called_once()
