"""/quiz — Sporcle-style list guessing games. Paste a list, the channel guesses, the bot fills in the board."""
import asyncio
import json
import os
import random
import time

import discord
from discord import app_commands
from discord.ext import commands

from core import chains, player_quiz
from core.quiz import EMBED_LIMIT, ParseError, Quiz, parse_list
from core.utils import et_now

_STATE_DIR = os.getenv("STATE_DIR", ".")
QUIZ_STATE_FILE = os.path.join(_STATE_DIR, "quiz_state.json")
CHAINS_RECENT_FILE = os.path.join(_STATE_DIR, "quiz_chains_recent.json")
CHAINS_RECENT_LIMIT = 100   # don't reuse a player until this many others have been used
CHAINS_POOL_TTL = 24 * 3600  # seconds to cache the player pool
PLAYER_RECENT_FILE = os.path.join(_STATE_DIR, "quiz_player_recent.json")
PLAYER_RECENT_LIMIT = 100
MAX_GUESS_LEN = 100         # longer messages are chat, not guesses
BOARD_EDIT_DELAY = 1.0      # seconds; batches rapid guesses into one edit
EMBED_COLOR = 0xAB0003


class QuizModal(discord.ui.Modal, title="New list quiz"):
    quiz_title = discord.ui.TextInput(
        label="Title", placeholder="Nationals 1st-round picks", max_length=200)
    answers = discord.ui.TextInput(
        label="Answers, one per line (label: answer | alias)",
        style=discord.TextStyle.paragraph,
        placeholder="2005: Ryan Zimmerman\n2009: Stephen Strasburg | Stras ? SDSU\n(| = alt spelling, ? = hint)",
        max_length=4000)

    def __init__(self, cog: "QuizCog", targeted: bool = False):
        super().__init__()
        self.cog = cog
        self.targeted = targeted

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.start_quiz(interaction, str(self.quiz_title), str(self.answers), self.targeted)


class QuizEditModal(discord.ui.Modal, title="Edit list quiz"):
    def __init__(self, cog: "QuizCog", q: Quiz):
        super().__init__()
        self.cog = cog
        self.quiz_title = discord.ui.TextInput(label="Title", default=q.title, max_length=200)
        self.answers = discord.ui.TextInput(
            label="Answers (found answers and hints carry over)", style=discord.TextStyle.paragraph,
            default=q.to_text(), max_length=4000)
        self.add_item(self.quiz_title)
        self.add_item(self.answers)

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog.apply_edit(interaction, str(self.quiz_title), str(self.answers))


class BoardView(discord.ui.View):
    """Button on the live board that reposts it at the bottom of the channel (same as /quiz board).
    Persistent (fixed custom_id, no timeout) so it keeps working across bot restarts."""

    def __init__(self, cog: "QuizCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Move board down", emoji="⬇️", style=discord.ButtonStyle.secondary,
                       custom_id="quiz:board")
    async def move_down(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.repost_board(interaction, via_button=True)


class QuizCog(commands.Cog):
    quiz = app_commands.Group(name="quiz", description="Sporcle-style list guessing games")

    def __init__(self, bot):
        self.bot = bot
        self.quizzes: dict[int, Quiz] = {}          # channel id -> quiz
        self._pending_edits: dict[int, asyncio.Task] = {}
        self._chain_pools: dict[str, tuple[float, dict[int, str]]] = {}   # mode -> (fetched at, pool)
        self._player_pools: dict[str, tuple[float, dict[int, dict]]] = {}
        self._name_team_option()
        self._load_state()

    async def cog_load(self):
        self.bot.add_view(BoardView(self))

    def _name_team_option(self):
        """Show /quiz player's favorite-team option as the team itself ("nationals: True").
        The team config loads before cogs, so the name is known when commands are synced."""
        name = getattr(self.bot, "favorite_team_name", None)
        if not isinstance(name, str) or not name:
            return
        slug = "_".join(name.lower().split())[:32]
        param = self.quiz_player._params["favorite_team"]
        param._rename = app_commands.locale_str(slug)
        full = getattr(self.bot, "favorite_team_full", None) or name.title()
        param.description = f"Only use {full} seasons (default: on — set False for any team)"

    # ── persistence ─────────────────────────────────────

    def _load_state(self):
        try:
            with open(QUIZ_STATE_FILE) as f:
                data = json.load(f)
            self.quizzes = {int(cid): Quiz.from_dict(q) for cid, q in data.items()}
        except (FileNotFoundError, json.JSONDecodeError, KeyError, TypeError):
            self.quizzes = {}

    def _save_state(self):
        tmp = QUIZ_STATE_FILE + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump({str(cid): q.to_dict() for cid, q in self.quizzes.items()}, f)
            os.replace(tmp, QUIZ_STATE_FILE)
        except Exception as e:
            print(f"[quiz] failed to save state: {e}")

    # ── board ───────────────────────────────────────────

    def _embed(self, q: Quiz, reveal: bool = False) -> discord.Embed:
        if reveal or q.done:
            status = "Final"
        elif q.targeted:
            status = f"Name the slot with your guess, e.g. \"{q.slots[0].label.split()[0]}{' Year' if q.slots[0].note else ''} Name\""
        else:
            status = "Type your guesses in the channel"
        body = q.render(reveal=reveal)
        if q.intro:
            body = f"{q.intro}\n{body}"
        embed = discord.Embed(title=q.title, description=body, color=EMBED_COLOR)
        used = sum(q.hints.values())
        hints = f" · 💡 {used} hint{'s' if used != 1 else ''}" if used else ""
        embed.set_footer(text=f"{q.progress()} found{hints} · {status}")
        return embed

    async def _edit_board(self, channel_id: int, reveal: bool = False):
        q = self.quizzes.get(channel_id)
        if not q or not q.board_message_id:
            return
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            return
        try:
            msg = channel.get_partial_message(q.board_message_id)
            await msg.edit(embed=self._embed(q, reveal=reveal))
        except discord.HTTPException as e:
            print(f"[quiz] board edit failed: {e}")

    def _schedule_edit(self, channel_id: int):
        """Coalesce bursts of correct guesses into a single board edit."""
        if channel_id in self._pending_edits:
            return

        async def _later():
            await asyncio.sleep(BOARD_EDIT_DELAY)
            self._pending_edits.pop(channel_id, None)
            await self._edit_board(channel_id)

        self._pending_edits[channel_id] = asyncio.create_task(_later())

    # ── commands ────────────────────────────────────────

    @quiz.command(name="new", description="Start a list quiz in this channel by pasting the answers")
    @app_commands.describe(targeted="Guesses must name the slot too, e.g. \"2015 Harper\" (default: off)")
    async def quiz_new(self, interaction: discord.Interaction, targeted: bool = False):
        if interaction.channel_id in self.quizzes:
            await interaction.response.send_message(
                "There's already a quiz running here — `/quiz end` it first.", ephemeral=True)
            return
        await interaction.response.send_modal(QuizModal(self, targeted))

    async def start_quiz(self, interaction: discord.Interaction, title: str, text: str,
                         targeted: bool = False):
        cid = interaction.channel_id
        if cid in self.quizzes:
            await interaction.response.send_message("Someone else just started a quiz here.", ephemeral=True)
            return
        try:
            slots = parse_list(text)
        except ParseError as e:
            await interaction.response.send_message(f"Couldn't read that list: {e}", ephemeral=True)
            return
        q = Quiz(title=title.strip(), slots=slots, starter_id=interaction.user.id, targeted=targeted)
        if q.max_render_len() > EMBED_LIMIT:
            await interaction.response.send_message(
                f"That list is too long to fit on one board ({len(slots)} entries). Try fewer entries "
                "or shorter labels.", ephemeral=True)
            return

        await interaction.response.send_message(embed=self._embed(q), view=BoardView(self))
        msg = await interaction.original_response()
        q.board_message_id = msg.id
        self.quizzes[cid] = q
        self._save_state()

    @quiz.command(name="end", description="End the quiz in this channel and reveal the answers")
    async def quiz_end(self, interaction: discord.Interaction):
        q = self.quizzes.get(interaction.channel_id)
        if not q:
            await interaction.response.send_message("No quiz running in this channel.", ephemeral=True)
            return
        if interaction.user.id != q.starter_id and not interaction.permissions.manage_messages:
            await interaction.response.send_message(
                f"Only <@{q.starter_id}> (who started it) or a mod can end this quiz.", ephemeral=True)
            return
        await self._finish(interaction.channel, gave_up=True, interaction=interaction)

    @quiz.command(name="edit", description="Edit the running quiz's list (add hints, fix answers)")
    async def quiz_edit(self, interaction: discord.Interaction):
        q = self.quizzes.get(interaction.channel_id)
        if not q:
            await interaction.response.send_message("No quiz running in this channel.", ephemeral=True)
            return
        if interaction.user.id != q.starter_id and not interaction.permissions.manage_messages:
            await interaction.response.send_message(
                f"Only <@{q.starter_id}> (who started it) or a mod can edit this quiz.", ephemeral=True)
            return
        if len(q.to_text()) > 4000:
            await interaction.response.send_message(
                "This list is too long to edit in Discord's text box (4000 characters).", ephemeral=True)
            return
        await interaction.response.send_modal(QuizEditModal(self, q))

    async def apply_edit(self, interaction: discord.Interaction, title: str, text: str):
        cid = interaction.channel_id
        q = self.quizzes.get(cid)   # re-read: guesses may have landed while the box was open
        if not q:
            await interaction.response.send_message("That quiz has ended.", ephemeral=True)
            return
        try:
            slots = parse_list(text)
        except ParseError as e:
            await interaction.response.send_message(f"Couldn't read that list: {e}", ephemeral=True)
            return
        trial = Quiz(title=title.strip(), slots=slots, starter_id=q.starter_id, targeted=q.targeted)
        if trial.max_render_len() > EMBED_LIMIT:
            await interaction.response.send_message("That list is too long to fit on one board.", ephemeral=True)
            return
        q.title = title.strip() or q.title
        q.replace_slots(slots)
        self._save_state()
        await interaction.response.send_message(f"✏️ Quiz updated — {q.progress()} found.", ephemeral=True)
        if q.done:
            await self._finish(interaction.channel, gave_up=False)
        else:
            self._schedule_edit(cid)

    @quiz.command(name="board", description="Repost the quiz board at the bottom of the channel")
    async def quiz_board(self, interaction: discord.Interaction):
        await self.repost_board(interaction)

    async def repost_board(self, interaction: discord.Interaction, via_button: bool = False):
        q = self.quizzes.get(interaction.channel_id)
        if not q:
            await interaction.response.send_message("No quiz running in this channel.", ephemeral=True)
            return
        old_id = q.board_message_id
        if via_button:
            # A plain channel message, not an interaction reply, so it doesn't quote the old board.
            await interaction.response.defer()
            new = await interaction.channel.send(embed=self._embed(q), view=BoardView(self))
        else:
            await interaction.response.send_message(embed=self._embed(q), view=BoardView(self))
            new = await interaction.original_response()
        q.board_message_id = new.id
        self._save_state()
        if old_id:
            try:
                await interaction.channel.get_partial_message(old_id).edit(
                    content=f"⬇️ [Board moved down]({new.jump_url})", embed=None, view=None)
            except discord.HTTPException:
                pass

    @quiz.command(name="hint", description="Reveal a hint for a random unsolved slot (or pick one)")
    @app_commands.describe(slot="Which slot to get a hint for (default: random)")
    async def quiz_hint(self, interaction: discord.Interaction, slot: str | None = None):
        q = self.quizzes.get(interaction.channel_id)
        if not q:
            await interaction.response.send_message("No quiz running in this channel.", ephemeral=True)
            return
        idx = None
        if slot is not None:
            if slot.startswith("#") and slot[1:].isdigit() and int(slot[1:]) < len(q.slots):
                idx = int(slot[1:])   # from autocomplete
            else:
                idx = next((i for i, s in enumerate(q.slots) if s.label.lower() == slot.strip().lower()), None)
            if idx is None:
                await interaction.response.send_message(f"No slot called `{slot}`.", ephemeral=True)
                return
        got = q.give_hint(idx)
        if got is None:
            msg = "That slot has no hints left (or is already solved)." if idx is not None else "No hints left!"
            await interaction.response.send_message(msg, ephemeral=True)
            return
        self._save_state()
        await interaction.response.send_message(f"💡 `{q.slots[got].label}` — {q.shown_hints(got)}")
        self._schedule_edit(interaction.channel_id)

    @quiz_hint.autocomplete("slot")
    async def quiz_hint_autocomplete(self, interaction: discord.Interaction, current: str):
        q = self.quizzes.get(interaction.channel_id)
        if not q:
            return []
        cur = current.lower()
        return [app_commands.Choice(name=q.slots[i].label[:100], value=f"#{i}")
                for i in q.hintable() if cur in q.slots[i].label.lower()][:25]

    # ── career chains ───────────────────────────────────

    @staticmethod
    def _load_recent(path: str) -> list[int]:
        try:
            with open(path) as f:
                return [int(x) for x in json.load(f)]
        except (FileNotFoundError, json.JSONDecodeError, TypeError, ValueError):
            return []

    @classmethod
    def _save_recent(cls, path: str, ids: list[int], limit: int):
        recent = [i for i in cls._load_recent(path) if i not in ids] + ids
        tmp = path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(recent[-limit:], f)
            os.replace(tmp, path)
        except Exception as e:
            print(f"[quiz] failed to save recent players to {path}: {e}")

    def _recent_chain_players(self) -> list[int]:
        return self._load_recent(CHAINS_RECENT_FILE)

    def _remember_chain_players(self, ids: list[int]):
        self._save_recent(CHAINS_RECENT_FILE, ids, CHAINS_RECENT_LIMIT)

    async def _chain_pool(self, session, mode: str, team_id: int | None) -> dict[int, str]:
        cached = self._chain_pools.get(mode)
        if cached and time.time() - cached[0] < CHAINS_POOL_TTL:
            return cached[1]
        season = et_now().year
        pool = (await chains.favorite_pool(session, team_id, season) if team_id
                else await chains.league_pool(session, season))
        if pool:
            self._chain_pools[mode] = (time.time(), pool)
        return pool

    @quiz.command(name="chains", description="Generate a career-chains quiz: name each player from the teams they played for")
    @app_commands.describe(count="How many players (default 5)",
                           any_team="Use players from every team, not just the favorite team (default: off)")
    async def quiz_chains(self, interaction: discord.Interaction,
                          count: app_commands.Range[int, 3, 10] = 5, any_team: bool = False):
        cid = interaction.channel_id
        if cid in self.quizzes:
            await interaction.response.send_message(
                "There's already a quiz running here — `/quiz end` it first.", ephemeral=True)
            return
        favorite = None if any_team else getattr(self.bot, "favorite_team", None)
        team_id = None if any_team else getattr(self.bot, "favorite_team_id", None)
        if not any_team and not (favorite and team_id):
            await interaction.response.send_message(
                "No FAVORITE_TEAM configured — use `any_team:True`.", ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            session = await self.bot.mlb_client.get_session()
            abbrevs = await chains.team_abbrevs(session)
            pool = await self._chain_pool(session, "any" if any_team else "favorite", team_id)
            players = await chains.pick_players(session, pool, count, abbrevs, favorite,
                                                set(self._recent_chain_players()))
        except Exception as e:
            print(f"[quiz] chain generation failed: {e}")
            players = []
        if len(players) < count:
            await interaction.followup.send("Couldn't build enough career chains right now — try again.")
            return
        if cid in self.quizzes:   # someone started one while we were fetching
            await interaction.followup.send("Someone else just started a quiz here.")
            return

        team_name = getattr(self.bot, "favorite_team_full", None) or favorite
        title = "Career chains" + ("" if any_team else f" — {team_name}")
        q = Quiz(title=title, slots=chains.make_slots(players, favorite), starter_id=interaction.user.id,
                 targeted=True)
        msg = await interaction.followup.send(embed=self._embed(q), view=BoardView(self), wait=True)
        q.board_message_id = msg.id
        self.quizzes[cid] = q
        self._save_state()
        self._remember_chain_players([p["id"] for p in players])

    # ── guess the player ────────────────────────────────

    async def _player_pool(self, session, team_id: int | None) -> dict[int, dict]:
        mode = f"team{team_id}" if team_id else "any"
        cached = self._player_pools.get(mode)
        if cached and time.time() - cached[0] < CHAINS_POOL_TTL:
            return cached[1]
        now = et_now()
        pool = await player_quiz.fetch_pool(
            session, player_quiz.last_complete_season(now.year, now.month), team_id)
        if pool:
            self._player_pools[mode] = (time.time(), pool)
        return pool

    @quiz.command(name="player", description="Guess the player from one season's stat line")
    @app_commands.describe(favorite_team="Only use seasons with the favorite team (default: on — set False for any team)")
    async def quiz_player(self, interaction: discord.Interaction, favorite_team: bool = True):
        cid = interaction.channel_id
        if cid in self.quizzes:
            await interaction.response.send_message(
                "There's already a quiz running here — `/quiz end` it first.", ephemeral=True)
            return
        # No favorite team configured: the (default-on) option just means any team.
        team_id = getattr(self.bot, "favorite_team_id", None) if favorite_team else None

        await interaction.response.defer(thinking=True)
        try:
            session = await self.bot.mlb_client.get_session()
            pool = await self._player_pool(session, team_id)
            recent = set(self._load_recent(PLAYER_RECENT_FILE))
            deep = random.random() < player_quiz.DEEP_CUT_CHANCE
            season = player_quiz.pick(pool, recent, deep=deep)
            if season is None and deep:
                deep, season = False, player_quiz.pick(pool, recent)
        except Exception as e:
            print(f"[quiz] player quiz generation failed: {e}")
            season = None
        if not season:
            await interaction.followup.send("Couldn't find a player right now — try again.")
            return
        if cid in self.quizzes:
            await interaction.followup.send("Someone else just started a quiz here.")
            return

        kind = "hitter" if season["group"] == "hitting" else "pitcher"
        title = f"Guess the {kind}"
        if team_id:
            title += f" — {getattr(self.bot, 'favorite_team_full', None) or self.bot.favorite_team}"
        if deep:
            title += " (deep cut 🔎)"
        q = Quiz(title=title, slots=[player_quiz.make_slot(season, team_hint=not team_id)],
                 starter_id=interaction.user.id,
                 intro=player_quiz.stat_line(season["group"], season["stat"]))
        msg = await interaction.followup.send(embed=self._embed(q), view=BoardView(self), wait=True)
        q.board_message_id = msg.id
        self.quizzes[cid] = q
        self._save_state()
        self._save_recent(PLAYER_RECENT_FILE, [season["id"]], PLAYER_RECENT_LIMIT)

    # ── guessing ────────────────────────────────────────

    def _results_text(self, q: Quiz, gave_up: bool) -> str:
        head = (f"**{q.title}** ended — {q.progress()} found." if gave_up
                else f"🎉 **{q.title}** complete! All {len(q.slots)} found.")
        board = q.leaderboard()
        if not board:
            return head
        medals = ["🥇", "🥈", "🥉"]
        rows = [f"{medals[i] if i < 3 else f'{i + 1}.'} <@{uid}> — {n}" for i, (uid, n) in enumerate(board)]
        return head + "\n" + "\n".join(rows)

    async def _finish(self, channel, gave_up: bool, interaction: discord.Interaction | None = None):
        """Repost the revealed board at the bottom of the channel, then the leaderboard."""
        q = self.quizzes.pop(channel.id, None)
        if not q:
            return
        self._save_state()
        task = self._pending_edits.pop(channel.id, None)
        if task:
            task.cancel()

        final = self._embed(q, reveal=True)
        if interaction:
            await interaction.response.send_message(embed=final)
            final_msg = await interaction.original_response()
        else:
            final_msg = await channel.send(embed=final)
        await channel.send(self._results_text(q, gave_up=gave_up),
                           allowed_mentions=discord.AllowedMentions.none())

        if q.board_message_id:
            try:
                await channel.get_partial_message(q.board_message_id).edit(
                    content=f"⬇️ [Final board below]({final_msg.jump_url})", embed=None, view=None)
            except discord.HTTPException:
                pass

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.content:
            return
        q = self.quizzes.get(message.channel.id)
        if not q or len(message.content) > MAX_GUESS_LEN:
            return

        newly = q.guess(message.content, message.author.id)
        if not newly:
            if q.is_ambiguous(message.content):
                await self._react(message, "❓")
            return

        self._save_state()
        await self._react(message, "✅")
        if q.done:
            await self._finish(message.channel, gave_up=False)
        else:
            self._schedule_edit(message.channel.id)

    @staticmethod
    async def _react(message: discord.Message, emoji: str):
        try:
            await message.add_reaction(emoji)
        except discord.HTTPException:
            pass


async def setup(bot):
    await bot.add_cog(QuizCog(bot))
