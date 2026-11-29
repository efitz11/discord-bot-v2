from core.visualizer import generate_pitch_plot, generate_zone_plot, generate_spray_chart, generate_game_spray_chart, generate_compare_percentiles_image, generate_player_percentiles_image, generate_compare_stats_image, generate_rolling_xwoba_chart, generate_winprob_chart, generate_player_card_image, generate_game_pitch_chart, _team_colors
import io
import asyncio
import dataclasses
import traceback
import discord
from typing import List, Optional, Union, Dict

from discord import app_commands
from discord.ext import commands
from datetime import datetime, timedelta


from core.utils import parse_date, et_now
from core.views import ExpiringView, OptionView, PagerView
from core.mlb_client import (PERCENTILE_DISPLAY_NAMES, BATTER_PERCENTILE_CATEGORIES,
                             PITCHER_PERCENTILE_CATEGORIES, player_headshot_url, Leader)

# Common shorthand typed directly (not via autocomplete) for /mlb leaders and
# /mlb team_leaders, e.g. "hr" -> "hitting|homeRuns". Without this, an
# unrecognized stat key silently returns blank values from the API response.
STAT_ABBREVIATIONS = {
    "hr": "hitting|homeRuns", "avg": "hitting|battingAverage", "rbi": "hitting|runsBattedIn",
    "obp": "hitting|onBasePercentage", "slg": "hitting|sluggingPercentage", "ops": "hitting|onBasePlusSlugging",
    "sb": "hitting|stolenBases", "bb": "hitting|walks", "so": "hitting|strikeouts", "k": "hitting|strikeouts",
    "2b": "hitting|doubles", "3b": "hitting|triples", "ab": "hitting|atBats", "tb": "hitting|totalBases",
    "h": "hitting|hits", "r": "hitting|runs", "g": "hitting|gamesPlayed",
    "w": "pitching|wins", "era": "pitching|earnedRunAverage", "whip": "pitching|walksAndHitsPerInningPitched",
    "sv": "pitching|saves", "ip": "pitching|inningsPitched",
}

# Counting stats accumulate with playing time, so restricting the leaderboard
# to the "qualified" pool (min PA/IP threshold) mostly just hides part-time
# players who happen to lead in these — default them to the full player pool.
COUNTING_STATS = {
    "homeRuns", "hits", "runs", "runsBattedIn", "stolenBases", "walks", "strikeouts",
    "wins", "saves", "doubles", "triples", "totalBases", "atBats", "gamesPlayed",
    "inningsPitched",
}

# Short column header for each stat key, shown instead of a generic "STAT" label.
STAT_ABBR_DISPLAY = {
    "homeRuns": "HR", "battingAverage": "AVG", "runsBattedIn": "RBI",
    "onBasePercentage": "OBP", "sluggingPercentage": "SLG", "onBasePlusSlugging": "OPS",
    "hits": "H", "runs": "R", "stolenBases": "SB", "walks": "BB", "strikeouts": "SO",
    "wins": "W", "earnedRunAverage": "ERA", "walksAndHitsPerInningPitched": "WHIP",
    "saves": "SV", "inningsPitched": "IP", "gamesPlayed": "G", "doubles": "2B",
    "triples": "3B", "atBats": "AB", "totalBases": "TB",
}

class PlayerAbsView(ExpiringView):
    def __init__(self, cog, player_id: str, date: str, milb: bool):
        super().__init__(timeout=600)
        self.cog = cog
        self.player_id = player_id
        self.date = date
        self.milb = milb

    @discord.ui.button(label="Show At-Bats", style=discord.ButtonStyle.secondary, emoji="⚾")
    async def show_abs(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._send_player_abs(interaction, self.player_id, self.date, self.milb, edit_original=True)
        self.stop()

class PitchPlotView(ExpiringView):
    def __init__(self, cog, player_id: str, date: str, labels: list[str]):
        super().__init__(timeout=600)
        self.cog = cog
        self.player_id = player_id
        self.date = date
        
        # Max 25 buttons in 5 rows
        for i, label in enumerate(labels, 1):
            if i > 25: break
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            btn.callback = self.create_callback(i, label)
            self.add_item(btn)

    def create_callback(self, ab_index, label):
        async def callback(interaction: discord.Interaction):
            # Disable the button that was clicked to prevent spam
            for child in self.children:
                if isinstance(child, discord.ui.Button) and child.label == label:
                    child.disabled = True
                    break
            
            # Update the original message to show the disabled button
            await interaction.response.edit_message(view=self)
            # Now send the actual pitch plot as a followup
            await self.cog._send_pitch_plot(interaction, self.player_id, ab_index, self.date)
        return callback



class HomeRunView(ExpiringView):
    def __init__(self, hrs: list):
        super().__init__(timeout=600)
        for hr in hrs:
            last_name = hr['batter'].split()[-1] if hr['batter'] else "?"
            num_str = f"({hr['num']})" if hr['num'] else ""
            label = f"{last_name} {num_str}"[:80]
            btn = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            btn.callback = self._make_callback(hr, label)
            self.add_item(btn)

    def _make_callback(self, hr: dict, label: str):
        async def callback(interaction: discord.Interaction):
            for child in self.children:
                if isinstance(child, discord.ui.Button) and child.label == label:
                    child.disabled = True
                    break
            await interaction.response.edit_message(view=self)

            inning_title = hr['inning'].title()
            statcast_parts = []
            if hr['pitch_type'] and hr['pitch_speed']:
                statcast_parts.append(f"{hr['pitch_speed']:.1f} mph {hr['pitch_type']}")
            elif hr['pitch_type']:
                statcast_parts.append(hr['pitch_type'])
            if hr['ev']:         statcast_parts.append(f"{hr['ev']:.1f} mph EV")
            if hr['dist']:       statcast_parts.append(f"{hr['dist']} ft")
            if hr['la']:         statcast_parts.append(f"{hr['la']}° LA")

            desc = f"**{inning_title}:** With **{hr['pitcher']}** pitching, {hr['desc']}"
            if statcast_parts:
                desc += f" *({' | '.join(statcast_parts)})*"
            if hr['video_url']:
                desc += f"\n> [🎥 **{hr['video_blurb'] or 'Watch'}**]({hr['video_url']})"

            embed = discord.Embed(
                title=f"⚾ {hr['batter_team']} {hr['batter']} — HR #{hr['num'] or '?'}",
                description=desc,
                color=discord.Color.red()
            )
            await interaction.followup.send(embed=embed)
        return callback


class MLBSlash(commands.Cog):

    def __init__(self, bot):
        self.bot = bot

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        """Fallback for any slash command that raises — log it and tell the user
        instead of leaving the interaction hanging on 'thinking…'."""
        original = getattr(error, "original", error)
        cmd = interaction.command.qualified_name if interaction.command else "?"
        print(f"[mlb] error in /{cmd}: {original!r}")
        traceback.print_exception(type(original), original, original.__traceback__)

        msg = f"Error running `/{cmd}`: `{type(original).__name__}: {original}`"
        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg)
            else:
                await interaction.response.send_message(msg)
        except discord.HTTPException:
            pass

    # Create a slash command group: /mlb
    mlb = app_commands.Group(name="mlb", description="MLB stats and scores commands")
    milb = app_commands.Group(name="milb", description="MiLB stats and scores commands")
    savant = app_commands.Group(name="savant", description="Baseball Savant / Statcast commands")
    mlb_game = app_commands.Group(name="game", description="Game-specific commands (plays, linescore, scoring plays)", parent=mlb)

    @mlb.command(name="line", description="Get a player's stat line for today or a specific date")
    @app_commands.describe(player="The player to search for")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def line(self, interaction: discord.Interaction, player: str, date: str = None):
        # Because we linked autocomplete below, "player" will typically contain the exact Player ID
        await self._send_player_line(interaction, player, date, milb=False)

    async def _send_player_line(self, interaction: discord.Interaction, player: str, date: str, milb: bool):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        stats_list = await self.bot.mlb_client.get_player_game_stats(player, date=parsed_date, milb=milb)

        if not stats_list:
            await interaction.followup.send(f"Could not find stats for that {'minor league ' if milb else ''}player.")
            return

        embed = discord.Embed(color=discord.Color.blue())

        if len(stats_list) == 1:
            stats = stats_list[0]
            embed.title = f"{stats.player_name} ({stats.team_abbrev}) {stats.date} {'vs' if stats.is_home else '@'} {stats.opp_abbrev}"
            embed.description = f"```python\n{stats.format_discord_code_block()}\n```"
        else:
            stats = stats_list[0]
            embed.title = f"{stats.player_name} ({stats.team_abbrev}) - {stats.date}"
            for i, s in enumerate(stats_list, 1):
                name = f"Game {i}: {'vs' if s.is_home else '@'} {s.opp_abbrev}"
                embed.add_field(name=name, value=f"```python\n{s.format_discord_code_block()}\n```", inline=False)

        if stats_list[0].headshot_url:
            embed.set_thumbnail(url=stats_list[0].headshot_url)

        # "Show At-Bats" button when batting stats exist (MLB: skipped for pitchers' lines)
        view = None
        has_pitching = any(s.pitching_stats is not None for s in stats_list if not s.info_message)
        has_batting = any(s.batting_stats is not None for s in stats_list if not s.info_message)
        if has_batting and (milb or not has_pitching):
            first = stats_list[0]
            view = PlayerAbsView(self, first.player_id, first.date, milb=milb)

        if view:
            view.message = await interaction.followup.send(embed=embed, view=view)
        else:
            await interaction.followup.send(embed=embed)


    async def _send_stat_cards(self, interaction: discord.Interaction, season_stats_list: list, league_label: str):
        """Render one baseball-card image per stat block (hitting/pitching) and send them
        together as a multi-embed followup."""
        cards = [st for st in season_stats_list if st.stats]
        if not cards:
            await interaction.followup.send("Could not find stats to render as an image for that player.")
            return

        headshot_bytes = await self._fetch_bytes(cards[0].headshot_url)

        files, embeds = [], []
        for i, st in enumerate(cards):
            bio_line = st.info_line.split("\n")[0]
            level_label = None
            if st.parent_org_abbrev:
                level_label = f"{st.level_abbrev} - {st.parent_org_abbrev}" if st.level_abbrev else st.parent_org_abbrev
            elif st.level_abbrev:
                level_label = st.level_abbrev

            headline, grid = st.card_headline_and_grid()
            multi_rows = st.card_multi_rows()

            buf = generate_player_card_image(
                player_name=st.player_name,
                team_abbrev=st.team_abbrev,
                stat_type=st.stat_type,
                years_label=st.years,
                is_career=st.is_career,
                bio_line=bio_line,
                league_label=league_label,
                level_label=level_label,
                headline=headline,
                grid=grid,
                multi_rows=multi_rows,
                headshot_bytes=headshot_bytes,
            )
            filename = f"card_{i}.png"
            files.append(discord.File(buf, filename=filename))
            embeds.append(discord.Embed(color=discord.Color.blue()).set_image(url=f"attachment://{filename}"))

        await interaction.followup.send(files=files, embeds=embeds)

    async def _fetch_bytes(self, url: str) -> Optional[bytes]:
        if not url:
            return None
        try:
            session = await self.bot.mlb_client.get_session()
            async with session.get(url) as resp:
                if resp.status == 200:
                    return await resp.read()
        except Exception:
            pass
        return None

    @line.autocomplete('player')
    async def player_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not current or len(current) < 2:
            return []

        players = await self.bot.mlb_client.search_players(current)

        
        fav_name = getattr(self.bot, 'favorite_team_name', None)
        fav_choices = []
        other_choices = []

        for p in players:
            team = p.get('name_display_club')
            # The Savant API returns mlb=1 for active Major Leaguers
            if team and p.get('mlb') == 1:
                name = p.get('name', 'Unknown')
                choice = app_commands.Choice(name=f"{name} ({team})"[:100], value=str(p.get('id', '')))
                if fav_name and fav_name in team.lower():
                    fav_choices.append(choice)
                else:
                    other_choices.append(choice)

        # Combine and return up to 25 matches for Discord's popup menu
        return (fav_choices + other_choices)[:25]

    @mlb.command(name="abs", description="Get a player's at-bats and video highlights for today or a specific date")
    @app_commands.describe(player="The player to search for")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def abs_command(self, interaction: discord.Interaction, player: str, date: str = None):
        await self._send_player_abs(interaction, player, date, milb=False)

    @abs_command.autocomplete('player')
    async def abs_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @mlb.command(name="plot", description="Generate a pitch plot for a player's at-bat")
    @app_commands.describe(player="Player name", ab_number="At-bat number (e.g. 1 for first AB). Defaults to most recent.", date="Date (e.g. today, yesterday, 2023-05-15)")
    @app_commands.autocomplete(player=player_autocomplete)
    async def plot_command(self, interaction: discord.Interaction, player: str, ab_number: int = None, date: str = None):
        await interaction.response.defer()
        await self._send_pitch_plot(interaction, player, ab_number, date)

    async def _send_pitch_plot(self, interaction: discord.Interaction, player_id_or_name: str, ab_number: Optional[int], date: str):
        parsed_date = parse_date(date)
        result = await self._build_pitch_plot(player_id_or_name, ab_number, parsed_date)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, file, total, ab_number, player_id = result

        async def render(n):
            r = await self._build_pitch_plot(player_id, n, parsed_date)
            return r if isinstance(r, str) else r[:3]

        view = PagerView(ab_number, total, render, label=lambda p, t: f"AB {p} of {t}")
        view.message = await interaction.followup.send(embed=embed, file=file, view=view)

    async def _build_pitch_plot(self, player_id_or_name: str, ab_number: Optional[int], parsed_date: str):
        """Returns (embed, file, total_abs, ab_number, player_id) or an error string."""
        
        # stats_list will typically have one GameStats object
        stats_list = await self.bot.mlb_client.get_player_game_stats(player_id_or_name, date=parsed_date, include_abs=True)
        if not stats_list:
            return "Could not find stats for that player."

        # Combine all at-bats from all games today (in case of double-header)
        all_abs = []
        for gs in stats_list:
            if gs.at_bats:
                all_abs.extend(gs.at_bats)
        
        if not all_abs:
            return "No at-bat data found for this player on this date."
            
        if ab_number is None:
            ab_number = len(all_abs)
            
        if ab_number < 1 or ab_number > len(all_abs):
            return f"Invalid at-bat number. Player had {len(all_abs)} at-bats in this game(s)."

            
        target_ab = all_abs[ab_number - 1]
        if not target_ab.pitches:
            return "No detailed pitch data available for this at-bat."
            
        # Generate the graphic
        loop = asyncio.get_event_loop()
        img_buffer = await loop.run_in_executor(None, generate_pitch_plot, target_ab.pitches, target_ab.stand)

        
        # Prepare file name
        safe_name = stats_list[0].player_name.replace(" ", "_").lower()
        filename = f"pitch_plot_{safe_name}_{ab_number}.png"
        file = discord.File(fp=img_buffer, filename=filename)
        
        desc = f"**Inning:** {target_ab.inning}\n**Pitcher:** {target_ab.pitcher_name}\n**Result:** {target_ab.description}"
        if target_ab.statcast_data:
            desc += f"\n**Statcast:** {target_ab.statcast_data}"

        challenges = [p for p in target_ab.pitches if p.challenge_overturned is not None]
        for p in challenges:
            outcome = "Overturned" if p.challenge_overturned else "Confirmed"
            desc += f"\n**ABS Challenge (Pitch #{p.number}):** {outcome}"

        embed = discord.Embed(
            title=f"Pitch Plot: {stats_list[0].player_name} - AB #{ab_number}",
            description=desc,
            color=discord.Color.blue()
        )
        embed.set_image(url=f"attachment://{filename}")
        return embed, file, len(all_abs), ab_number, stats_list[0].player_id



    async def team_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        teams = [
            ("All Teams", "all"),
            ("Washington Nationals", "wsh"),
            ("Atlanta Braves", "atl"),
            ("Miami Marlins", "mia"),
            ("New York Mets", "nym"),
            ("Philadelphia Phillies", "phi"),
            ("Chicago Cubs", "chc"),
            ("Cincinnati Reds", "cin"),
            ("Milwaukee Brewers", "mil"),
            ("Pittsburgh Pirates", "pit"),
            ("St. Louis Cardinals", "stl"),
            ("Arizona Diamondbacks", "ari"),
            ("Colorado Rockies", "col"),
            ("Los Angeles Dodgers", "lad"),
            ("San Diego Padres", "sd"),
            ("San Francisco Giants", "sf"),
            ("Baltimore Orioles", "bal"),
            ("Boston Red Sox", "bos"),
            ("New York Yankees", "nyy"),
            ("Tampa Bay Rays", "tb"),
            ("Toronto Blue Jays", "tor"),
            ("Chicago White Sox", "cws"),
            ("Cleveland Guardians", "cle"),
            ("Detroit Tigers", "det"),
            ("Kansas City Royals", "kc"),
            ("Minnesota Twins", "min"),
            ("Houston Astros", "hou"),
            ("Los Angeles Angels", "laa"),
            ("Athletics", "ath"),
            ("Seattle Mariners", "sea"),
            ("Texas Rangers", "tex"),
        ]
        
        choices = []
        q = current.lower()
        for name, value in teams:
            if q in name.lower() or q in value.lower():
                choices.append(app_commands.Choice(name=name, value=value))
        return choices[:25]

    @mlb_game.command(name="scoringplays", description="Get all scoring plays for a team in a game.")
    @app_commands.describe(team="The team to get scoring plays for (e.g. wsh, nationals)")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def game_scoring_plays(self, interaction: discord.Interaction, team: str, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        games = await self.bot.mlb_client.get_games_with_scoring_plays(team, date=parsed_date)

        if not games:
            await interaction.followup.send("Could not find a game for that team on the specified date.")
            return

        embeds = []
        for i, game in enumerate(games, 1):
            embed = discord.Embed(color=discord.Color.blue())

            final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
            title = f"🏁 {game.away.abbreviation} @ {game.home.abbreviation} - {final_str}" if game.abstract_state == "Final" else \
                    f"🔴 {game.away.abbreviation} @ {game.home.abbreviation} - {game.status}" if game.abstract_state == "Live" else \
                    f"🗓️ {game.away.abbreviation} @ {game.home.abbreviation} - {game.status}"
            if len(games) > 1: title += f" (Game {i})"
            embed.title = title

            desc = f"```python\n{game.format_score_line()}\n```\n"
            if game.scoring_plays:
                desc += "### Scoring Plays\n"
                for sp in game.scoring_plays:
                    pitching = f"With **{sp.pitcher_name}** pitching, " if sp.pitcher_name else ""
                    desc += f"**{sp.inning.title()}:** {pitching}{sp.description}\n"
                    if sp.video_url: desc += f"> [🎥 **{sp.video_blurb}**]({sp.video_url})\n"
                    desc += "\n"
            else:
                desc += "\nNo scoring plays found for this team in this game."

            embed.description = desc[:4096].strip()
            embeds.append(embed)

        await interaction.followup.send(embeds=embeds)

    @game_scoring_plays.autocomplete('team')
    async def game_scoring_plays_team_ac(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @mlb_game.command(name="plays", description="Get play-by-play for a team's batting side of a specific inning.")
    @app_commands.describe(team="The team (e.g. wsh, nationals)", inning="Inning number (defaults to the most recent inning)", date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def game_plays(self, interaction: discord.Interaction, team: str, inning: int = None, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)
        result = await self._build_game_plays(team, inning, parsed_date)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, _, total, inning = result

        async def render(n):
            r = await self._build_game_plays(team, n, parsed_date)
            return r if isinstance(r, str) else r[:3]

        view = PagerView(inning, total, render, label=lambda p, t: f"Inning {p}")
        view.message = await interaction.followup.send(embed=embed, view=view)

    async def _build_game_plays(self, team: str, inning: Optional[int], parsed_date: str):
        """Returns (embed, None, innings_so_far, inning) or an error string."""
        game, plays, team_abbrev, team_half, inning = await self.bot.mlb_client.get_game_plays_for_inning(team, inning, date=parsed_date)

        if game is None:
            return "Could not find a game for that team on the specified date."

        half_label = "Top" if team_half == 'top' else "Bot"
        opp_abbrev = game.home.abbreviation if team_half == 'top' else game.away.abbreviation

        final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
        game_title = f"{game.away.abbreviation} @ {game.home.abbreviation}"
        if game.abstract_state == "Final":
            game_title += f" — {final_str}"
        elif game.abstract_state == "Live":
            game_title += f" — {game.status}"

        embed = discord.Embed(
            title=f"{half_label} {inning} — {team_abbrev} batting vs {opp_abbrev}",
            description=f"*{game_title}*\n\n",
            color=discord.Color.blue()
        )

        if not plays:
            embed.description += f"No plays found for the {'top' if team_half == 'top' else 'bottom'} of inning {inning}."
        else:
            desc = embed.description
            for i, play in enumerate(plays, 1):
                event = play['event'] or 'Play'
                outs = play['outs_before']
                outs_str = f"{outs} out" if outs == 1 else f"{outs} outs"
                prefix = f"({play['count']}, {outs_str})"
                score_suffix = f" {play['score']}" if play['score'] else ""
                if play['is_scoring']:
                    line = f"**{i}. {event}** {prefix}: __{play['desc']}__{score_suffix}\n"
                else:
                    line = f"**{i}. {event}** {prefix}: {play['desc']}{score_suffix}\n"
                if play['video_url']:
                    line += f"> [🎥 **{play['video_blurb'] or 'Watch'}**]({play['video_url']})\n"
                line += "\n"
                desc += line
            embed.description = desc[:4096].strip()

        return embed, None, max(game.inning or 1, inning), inning

    @game_plays.autocomplete('team')
    async def game_plays_team_ac(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @mlb_game.command(name="linescore", description="Get the inning-by-inning linescore for a team's game.")
    @app_commands.describe(team="The team (e.g. wsh, nationals)", date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def game_linescore(self, interaction: discord.Interaction, team: str, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        game, ls_data = await self.bot.mlb_client.get_game_linescore_data(team, date=parsed_date)

        if game is None:
            await interaction.followup.send("Could not find a game for that team on the specified date.")
            return
        if ls_data is None:
            await interaction.followup.send("Could not fetch linescore data for that game.")
            return

        innings = ls_data.get('innings', [])
        totals = ls_data.get('teams', {})

        away_abbr = game.away.abbreviation
        home_abbr = game.home.abbreviation

        away_inn_runs = [inn.get('away', {}).get('runs') for inn in innings]
        home_inn_runs = [inn.get('home', {}).get('runs') for inn in innings]

        # Column width per inning: 2 if either team scored ≥10 that inning, else 1
        col_widths = []
        for a, h in zip(away_inn_runs, home_inn_runs):
            col_widths.append(2 if (a is not None and a >= 10) or (h is not None and h >= 10) else 1)

        def inn_label(inn_dict, i):
            num = inn_dict.get('num', i + 1)
            return str(num % 10)  # last digit for extra innings

        def fmt_run(runs, width):
            if runs is None:
                return 'x'.rjust(width)
            return str(runs).rjust(width)

        header = '    '
        for i, inn in enumerate(innings):
            header += inn_label(inn, i).rjust(col_widths[i]) + ' '
        header += '|  R  H E'

        away_line = away_abbr.ljust(3) + ' '
        for i, r in enumerate(away_inn_runs):
            away_line += fmt_run(r, col_widths[i]) + ' '
        a_r = totals.get('away', {}).get('runs', game.away.score)
        a_h = totals.get('away', {}).get('hits', game.away.hits)
        a_e = totals.get('away', {}).get('errors', game.away.errors)
        away_line += f'| {a_r:>2} {a_h:>2} {a_e}'

        home_line = home_abbr.ljust(3) + ' '
        for i, r in enumerate(home_inn_runs):
            home_line += fmt_run(r, col_widths[i]) + ' '
        h_r = totals.get('home', {}).get('runs', game.home.score)
        h_h = totals.get('home', {}).get('hits', game.home.hits)
        h_e = totals.get('home', {}).get('errors', game.home.errors)
        home_line += f'| {h_r:>2} {h_h:>2} {h_e}'

        final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
        if game.abstract_state == "Final":
            title = f"🏁 {away_abbr} @ {home_abbr} — {final_str}"
        elif game.abstract_state == "Live":
            half = "▲" if game.is_top_inning else "▼"
            title = f"🔴 {away_abbr} @ {home_abbr} — {half}{game.inning}"
        else:
            title = f"🗓️ {away_abbr} @ {home_abbr} — {game.status}"

        embed = discord.Embed(
            title=title,
            description=f"```\n{header}\n{away_line}\n{home_line}\n```",
            color=discord.Color.blue()
        )
        await interaction.followup.send(embed=embed)

    @game_linescore.autocomplete('team')
    async def game_linescore_team_ac(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @mlb_game.command(name="winprob", description="Win probability chart for a team's game.")
    @app_commands.describe(team="The team (e.g. wsh, nationals)", date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def game_winprob(self, interaction: discord.Interaction, team: str, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        game, wp_plays = await self.bot.mlb_client.get_game_win_probability(team, date=parsed_date)
        if game is None:
            await interaction.followup.send("Could not find a game for that team on the specified date.")
            return
        # Keep only plays that carry a win-probability value
        wp_plays = [p for p in (wp_plays or []) if p.get("homeTeamWinProbability") is not None]
        if len(wp_plays) < 2:
            await interaction.followup.send("Win probability isn't available for that game yet (it may not have started).")
            return

        team_id = await self.bot.mlb_client.get_team_id(team)
        is_home = team_id == game.home.id
        team_abbr = game.home.abbreviation if is_home else game.away.abbreviation
        opp_abbr = game.away.abbreviation if is_home else game.home.abbreviation

        # Win probability from the queried team's perspective
        wp = []
        for p in wp_plays:
            home_wp = p["homeTeamWinProbability"]
            wp.append(home_wp if is_home else 100.0 - home_wp)

        # Inning boundary ticks
        inning_ticks = []
        last_inn = None
        for i, p in enumerate(wp_plays):
            inn = p.get("about", {}).get("inning")
            if inn != last_inn:
                inning_ticks.append((i, str(inn)))
                last_inn = inn

        # Biggest swing (toward either team) — only annotate if it's a real turning point
        def _wpa(p):
            return abs(p.get("homeTeamWinProbabilityAdded") or 0.0)
        swing = None
        s_i = max(range(len(wp_plays)), key=lambda i: _wpa(wp_plays[i]))
        if _wpa(wp_plays[s_i]) >= 10:
            s_about = wp_plays[s_i].get("about", {})
            half = "T" if s_about.get("halfInning") == "top" else "B"
            s_desc = wp_plays[s_i].get("result", {}).get("description", "")
            swing = (s_i, f"{half}{s_about.get('inning', '')}: {s_desc}")

        team_color = _team_colors(team_abbr)[0]
        opp_color = _team_colors(opp_abbr)[0]

        if game.abstract_state == "Final":
            state = "Final" if game.inning == 9 else f"Final/{game.inning}"
        elif game.abstract_state == "Live":
            state = f"{'Top' if game.is_top_inning else 'Bot'} {game.inning}"
        else:
            state = game.status
        header = f"{game.away.abbreviation} {game.away.score} @ {game.home.abbreviation} {game.home.score} ({state})"

        loop = asyncio.get_event_loop()
        buf = await loop.run_in_executor(
            None, generate_winprob_chart, wp, inning_ticks,
            team_abbr, opp_abbr, header, team_color, opp_color, swing,
        )

        if game.abstract_state == "Final":
            title = f"🏁 {game.away.abbreviation} @ {game.home.abbreviation} — {state}"
        elif game.abstract_state == "Live":
            title = f"🔴 {game.away.abbreviation} @ {game.home.abbreviation} — {state}"
        else:
            title = f"🗓️ {game.away.abbreviation} @ {game.home.abbreviation} — {state}"

        embed = discord.Embed(title=f"{title} · Win Probability", color=discord.Color.blue())
        embed.set_image(url="attachment://winprob.png")
        await interaction.followup.send(embed=embed, file=discord.File(buf, filename="winprob.png"))

    @game_winprob.autocomplete('team')
    async def game_winprob_team_ac(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @mlb.command(name="pace", description="Calculate a player's projected 162-game season totals.")
    @app_commands.describe(player="The player to calculate pace for")
    @app_commands.autocomplete(player=player_autocomplete)
    async def pace(self, interaction: discord.Interaction, player: str):
        await interaction.response.defer()
        pace_data = await self.bot.mlb_client.get_player_pace_stats(player)
        
        if not pace_data:
            await interaction.followup.send("Could not find stats for that player.")
            return

        embed = discord.Embed(
            title=f"162-Game Pace: {pace_data.player_name}",
            url=pace_data.player_url,
            color=discord.Color.blue(),
            description=f"Projected over 162 games based on **{pace_data.team_abbrev}'s** {pace_data.team_gp} games played."
        )
        embed.set_thumbnail(url=f"https://img.mlbstatic.com/mlb-photos/api/v1/people/{pace_data.player_id}/headshot/67/at-bat")

        embed.description += f"\n```python\n{pace_data.format_discord_code_block()}\n```"
        await interaction.followup.send(embed=embed)

    @mlb.command(name="log", description="Get a player's last N games stat log")
    @app_commands.describe(player="The player to search for", games="Number of games to show (default: 5)", date="Show N games on or before this date (e.g. 4/7/26, yesterday)")
    @app_commands.autocomplete(player=player_autocomplete)
    async def log(self, interaction: discord.Interaction, player: str, games: int = 5, date: str = None):
        await self._send_player_log(interaction, player, games, date, milb=False)

    async def _send_player_log(self, interaction: discord.Interaction, player: str, games: int, date: str, milb: bool):
        await interaction.response.defer()
        parsed_date = parse_date(date) if date else None
        log_data = await self.bot.mlb_client.get_player_game_log(player, n=games, before_date=parsed_date, milb=milb)

        if not log_data:
            await interaction.followup.send("Could not find stats for that player.")
            return

        embed = discord.Embed(
            title=f"Last {len(log_data.rows)} Games — {log_data.player_name} ({log_data.team_abbrev})",
            description=f"```\n{log_data.format_log()}\n```",
            color=discord.Color.blue(),
        )
        await interaction.followup.send(embed=embed)

    @mlb.command(name="transactions", description="Get a player's transactions for a season")
    @app_commands.describe(player="The player to search for", year="Season year (e.g. 2024). Defaults to current year.")
    @app_commands.autocomplete(player=player_autocomplete)
    async def transactions(self, interaction: discord.Interaction, player: str, year: int = None):
        await interaction.response.defer()
        result = await self.bot.mlb_client.get_player_transactions(player, year=year)

        if not result:
            await interaction.followup.send("Could not find that player.")
            return

        player_info = result['player']
        txns = result['transactions']
        display_year = result['year']

        if not txns:
            await interaction.followup.send(
                f"No transactions found for **{player_info['name']}** in {display_year}."
            )
            return

        lines = []
        for t in txns:
            date = t.get('date', '')
            desc = t.get('description', '')
            lines.append(f"{date}  {desc}")

        body = "\n".join(lines)
        # Discord code block limit — truncate if enormous
        if len(body) > 3800:
            body = body[:3797] + "..."

        embed = discord.Embed(
            title=f"{display_year} Transactions — {player_info['name']}",
            description=f"```\n{body}\n```",
            color=discord.Color.blue(),
        )
        embed.set_footer(text=f"{len(txns)} transaction(s)")
        await interaction.followup.send(embed=embed)



    @savant.command(name="percentiles", description="Get a player's Baseball Savant percentiles")
    @app_commands.describe(player="Player name to search for", year="Target year (e.g., 2024)",
                            image="Render a Savant-style chart image instead of a text table")
    async def percentiles(self, interaction: discord.Interaction, player: str, year: str = None, image: bool = False):

        await interaction.response.defer()
        try:
            stats_raw = await self.bot.mlb_client.get_player_percentiles(player, year=year)

            if not stats_raw:
                await interaction.followup.send(f"No savant data found for **{player}**.")
                return

            team_display = f" ({stats_raw.team_abbrev})" if stats_raw.team_abbrev else ""
            embed = discord.Embed(
                title=f"{stats_raw.year} {stats_raw.stat_type} Percentiles — {stats_raw.player_name}{team_display}",
                color=discord.Color.red()
            )
            if image:
                display_names = {
                    **PERCENTILE_DISPLAY_NAMES,
                    "sprint_speed":     "Sprint Speed",
                    "oaa":              "Range (OAA)",
                    "runner_run_value": "Baserunning",
                }
                category_list = BATTER_PERCENTILE_CATEGORIES if stats_raw.stat_type == "Batter" else PITCHER_PERCENTILE_CATEGORIES
                lookup = {row['stat']: row for row in stats_raw.percentiles}

                def rows_for(stat_names):
                    return [(display_names.get(s, s.replace("_", " ").title()),
                             lookup[s]['value'], lookup[s].get('raw', ""))
                            for s in stat_names if s in lookup]

                sections = [(cat, rows) for cat, targets in category_list if (rows := rows_for(targets))]
                assigned = {t for _, targets in category_list for t in targets}
                if (other := rows_for([s for s in lookup if s not in assigned])):
                    sections.append(("Other", other))
                if not sections:
                    await interaction.followup.send(f"No percentile data found for **{player}**.")
                    return

                headshot = None
                if stats_raw.player_id:
                    try:
                        session = await self.bot.mlb_client.get_session()
                        async with session.get(player_headshot_url(stats_raw.player_id)) as resp:
                            if resp.status == 200:
                                headshot = await resp.read()
                    except Exception:
                        pass

                buf = generate_player_percentiles_image(
                    f"{stats_raw.player_name}{team_display}", stats_raw.year, sections,
                    team=stats_raw.team_abbrev, headshot=headshot,
                )
                embed.set_image(url="attachment://percentiles.png")
                await interaction.followup.send(embed=embed, file=discord.File(buf, filename="percentiles.png"))
                return
            stats_raw.apply_to_embed(embed)
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"Error fetching percentiles: {e}")

    @percentiles.autocomplete('player')
    async def percentiles_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @savant.command(name="compare_percentiles", description="Compare two players' Savant percentiles side-by-side")
    @app_commands.describe(player1="First player", player2="Second player", year="Season year (default: current)",
                            mode="Bar style: relative (gap between players) or absolute (each player's own value)")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Relative (highlight the gap)", value="relative"),
        app_commands.Choice(name="Absolute (each player's own bar)", value="absolute"),
    ])
    async def compare_percentiles(self, interaction: discord.Interaction, player1: str, player2: str, year: str = None,
                                   mode: app_commands.Choice[str] = None):
        await interaction.response.defer()
        try:
            p1_data, p2_data = await asyncio.gather(
                self.bot.mlb_client.get_player_percentiles(player1, year=year),
                self.bot.mlb_client.get_player_percentiles(player2, year=year),
            )
        except Exception as e:
            await interaction.followup.send(f"Error fetching percentiles: {e}")
            return

        if not p1_data:
            await interaction.followup.send(f"No Savant data found for **{player1}**.")
            return
        if not p2_data:
            await interaction.followup.send(f"No Savant data found for **{player2}**.")
            return

        # Shared labels, with longer variants where the comparison image has room
        display_names = {
            **PERCENTILE_DISPLAY_NAMES,
            "sprint_speed":     "Sprint Speed",
            "oaa":              "Range (OAA)",
            "runner_run_value": "Baserunning",
        }

        # Use p1's stat_type to pick category layout; warn if they differ
        stat_type = p1_data.stat_type
        category_list = BATTER_PERCENTILE_CATEGORIES if stat_type == "Batter" else PITCHER_PERCENTILE_CATEGORIES

        p1_lookup = {row['stat']: row for row in p1_data.percentiles}
        p2_lookup = {row['stat']: row for row in p2_data.percentiles}
        all_stats = set(p1_lookup) | set(p2_lookup)

        def build_section(stat_names):
            rows = []
            for stat in stat_names:
                if stat not in all_stats:
                    continue
                label = display_names.get(stat, stat.replace("_", " ").title())
                v1 = p1_lookup[stat]['value'] if stat in p1_lookup else 0
                v2 = p2_lookup[stat]['value'] if stat in p2_lookup else 0
                r1 = p1_lookup[stat].get('raw', "") if stat in p1_lookup else ""
                r2 = p2_lookup[stat].get('raw', "") if stat in p2_lookup else ""
                rows.append((label, v1, v2, r1, r2))
            return rows

        p1_name = p1_data.player_name.split()[-1]  # last name for brevity
        p2_name = p2_data.player_name.split()[-1]

        assigned = set()
        sections = []
        for cat_name, targets in category_list:
            rows = build_section(targets)
            if rows:
                sections.append((cat_name, rows))
                assigned.update(t for t in targets if t in all_stats)

        other_stats = [s for s in (p1_lookup.keys() | p2_lookup.keys()) if s not in assigned]
        if other_stats:
            rows = build_section(other_stats)
            if rows:
                sections.append(("Other", rows))

        if not sections:
            await interaction.followup.send("No overlapping stats found between these two players.")
            return

        year_str = p1_data.year
        p1_label = f"{p1_data.player_name} ({p1_data.team_abbrev})"
        p2_label = f"{p2_data.player_name} ({p2_data.team_abbrev})"

        async def _fetch_headshot(player_id):
            if not player_id:
                return None
            try:
                session = await self.bot.mlb_client.get_session()
                async with session.get(player_headshot_url(player_id)) as resp:
                    if resp.status == 200:
                        return await resp.read()
            except Exception:
                pass
            return None

        p1_headshot, p2_headshot = await asyncio.gather(
            _fetch_headshot(p1_data.player_id),
            _fetch_headshot(p2_data.player_id),
        )

        buf = generate_compare_percentiles_image(
            p1_label, p2_label,
            year_str, stat_type,
            sections,
            p1_team=p1_data.team_abbrev, p2_team=p2_data.team_abbrev,
            p1_headshot=p1_headshot, p2_headshot=p2_headshot,
            mode=mode.value if mode else "relative",
        )
        embed = discord.Embed(
            title=f"{p1_data.player_name} vs {p2_data.player_name} percentile comparison ({year_str})",
            color=discord.Color.blurple(),
        )
        embed.set_image(url="attachment://percentile_comparison.png")
        if mode and mode.value == "absolute":
            embed.set_footer(text="Bars show each player's own percentile (circle) and raw stat (outer edge). Blue = better, red = worse, gray = tied.")
        else:
            embed.set_footer(text="Circle = percentile lead of the better player; longer bar = larger gap. Raw stats sit inside the bars by the center.")
        await interaction.followup.send(embed=embed, file=discord.File(buf, filename="percentile_comparison.png"))

    @compare_percentiles.autocomplete('player1')
    async def compare_p1_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @compare_percentiles.autocomplete('player2')
    async def compare_p2_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @savant.command(name="compare_years", description="Compare one player's Savant percentiles across two seasons")
    @app_commands.describe(player="Player name to search for", year1="First season year", year2="Second season year",
                            mode="Bar style: relative (gap between seasons) or absolute (each season's own value)")
    @app_commands.choices(mode=[
        app_commands.Choice(name="Relative (highlight the gap)", value="relative"),
        app_commands.Choice(name="Absolute (each season's own bar)", value="absolute"),
    ])
    async def compare_years(self, interaction: discord.Interaction, player: str, year1: str, year2: str,
                             mode: app_commands.Choice[str] = None):
        await interaction.response.defer()
        try:
            p1_data, p2_data = await asyncio.gather(
                self.bot.mlb_client.get_player_percentiles(player, year=year1),
                self.bot.mlb_client.get_player_percentiles(player, year=year2),
            )
        except Exception as e:
            await interaction.followup.send(f"Error fetching percentiles: {e}")
            return

        if not p1_data:
            await interaction.followup.send(f"No Savant data found for **{player}** in {year1}.")
            return
        if not p2_data:
            await interaction.followup.send(f"No Savant data found for **{player}** in {year2}.")
            return

        # Shared labels, with longer variants where the comparison image has room
        display_names = {
            **PERCENTILE_DISPLAY_NAMES,
            "sprint_speed":     "Sprint Speed",
            "oaa":              "Range (OAA)",
            "runner_run_value": "Baserunning",
        }

        # Use p1's stat_type to pick category layout; warn if they differ
        stat_type = p1_data.stat_type
        category_list = BATTER_PERCENTILE_CATEGORIES if stat_type == "Batter" else PITCHER_PERCENTILE_CATEGORIES

        p1_lookup = {row['stat']: row for row in p1_data.percentiles}
        p2_lookup = {row['stat']: row for row in p2_data.percentiles}
        all_stats = set(p1_lookup) | set(p2_lookup)

        def build_section(stat_names):
            rows = []
            for stat in stat_names:
                if stat not in all_stats:
                    continue
                label = display_names.get(stat, stat.replace("_", " ").title())
                v1 = p1_lookup[stat]['value'] if stat in p1_lookup else 0
                v2 = p2_lookup[stat]['value'] if stat in p2_lookup else 0
                r1 = p1_lookup[stat].get('raw', "") if stat in p1_lookup else ""
                r2 = p2_lookup[stat].get('raw', "") if stat in p2_lookup else ""
                rows.append((label, v1, v2, r1, r2))
            return rows

        assigned = set()
        sections = []
        for cat_name, targets in category_list:
            rows = build_section(targets)
            if rows:
                sections.append((cat_name, rows))
                assigned.update(t for t in targets if t in all_stats)

        other_stats = [s for s in (p1_lookup.keys() | p2_lookup.keys()) if s not in assigned]
        if other_stats:
            rows = build_section(other_stats)
            if rows:
                sections.append(("Other", rows))

        if not sections:
            await interaction.followup.send(f"No overlapping stats found for **{player}** between {year1} and {year2}.")
            return

        p1_label = f"{p1_data.year} ({p1_data.team_abbrev})"
        p2_label = f"{p2_data.year} ({p2_data.team_abbrev})"

        headshot = None
        if p1_data.player_id:
            try:
                session = await self.bot.mlb_client.get_session()
                async with session.get(player_headshot_url(p1_data.player_id)) as resp:
                    if resp.status == 200:
                        headshot = await resp.read()
            except Exception:
                pass

        buf = generate_compare_percentiles_image(
            p1_label, p2_label,
            p1_data.player_name, stat_type,
            sections,
            p1_team=p1_data.team_abbrev, p2_team=p2_data.team_abbrev,
            p1_headshot=headshot, p2_headshot=headshot,
            mode=mode.value if mode else "relative",
        )
        embed = discord.Embed(
            title=f"{p1_data.player_name} — {p1_data.year} vs {p2_data.year} percentile comparison",
            color=discord.Color.blurple(),
        )
        embed.set_image(url="attachment://percentile_comparison.png")
        if mode and mode.value == "absolute":
            embed.set_footer(text="Bars show each season's own percentile (circle) and raw stat (outer edge). Blue = better, red = worse, gray = tied.")
        else:
            embed.set_footer(text="Circle = percentile lead of the better season; longer bar = larger gap. Raw stats sit inside the bars by the center.")
        await interaction.followup.send(embed=embed, file=discord.File(buf, filename="percentile_comparison.png"))

    @compare_years.autocomplete('player')
    async def compare_years_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @savant.command(name="chart", description="Chart a player's rolling Statcast stats")
    @app_commands.describe(player="Player name", type="Chart type", window="Rolling window size (default: 100 PAs)")
    @app_commands.choices(
        type=[app_commands.Choice(name="Rolling xwOBA", value="rolling_xwoba")],
        window=[
            app_commands.Choice(name="50 PAs",  value=50),
            app_commands.Choice(name="100 PAs", value=100),
            app_commands.Choice(name="250 PAs", value=250),
        ],
    )
    async def savant_chart(self, interaction: discord.Interaction, player: str, type: app_commands.Choice[str], window: app_commands.Choice[int] = None):
        await interaction.response.defer()
        win = window.value if window else 100

        if type.value == "rolling_xwoba":
            data = await self.bot.mlb_client.get_rolling_xwoba(player)
            if not data:
                await interaction.followup.send(f"No Savant rolling data found for **{player}**.")
                return

            def build(w: int):
                points = data['windows'].get(w, [])
                if not points:
                    return f"Not enough plate appearances for a {w}-PA rolling window yet."
                buf = generate_rolling_xwoba_chart(points, data['player_name'], data['team_abbrev'], w)
                label = f"{data['player_name']} ({data['team_abbrev']})" if data['team_abbrev'] else data['player_name']
                embed = discord.Embed(
                    title=f"{label} — {w} PA Rolling xwOBA",
                    color=discord.Color.red(),
                )
                embed.set_image(url="attachment://rolling_xwoba.png")
                embed.set_footer(text=f"{points[0]['date']} → {points[-1]['date']}")
                return embed, discord.File(buf, filename="rolling_xwoba.png")

            result = build(win)
            if isinstance(result, str):
                await interaction.followup.send(result)
                return

            async def render(key):
                return build(int(key))

            view = OptionView({"50": "50 PA", "100": "100 PA", "250": "250 PA"}, str(win), render)
            embed, file = result
            view.message = await interaction.followup.send(embed=embed, file=file, view=view)

    @savant_chart.autocomplete('player')
    async def savant_chart_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)


    @mlb.command(name="highlights", description="Get video highlights for a player or team")
    @app_commands.describe(query="Player or team name", date="Date (YYYY-MM-DD)")
    async def highlights(self, interaction: discord.Interaction, query: str, date: str = None):
        await interaction.response.defer()
        try:
            hl_list = await self.bot.mlb_client.get_highlights(query, date=date)
            if not hl_list:
                await interaction.followup.send(f"No highlights found for **{query}**.")
                return

            embed = discord.Embed(
                title=f"Highlights: {query.title()}",
                color=discord.Color.blue()
            )
            
            desc = ""
            for hi in hl_list:
                line = f"🎥 **[{hi.title}]({hi.url})** ({hi.duration})\n"
                if hi.description:
                    line += f"> *{hi.description}*\n\n"
                else:
                    line += "\n"
                
                # Discord embeds max out at 4096 characters in the description
                if len(desc) + len(line) > 4096:
                    break
                desc += line
                    
            embed.description = desc.strip()
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"Error fetching highlights: {e}")

    @highlights.autocomplete('query')
    async def highlights_query_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        team_choices = [c for c in await self.team_autocomplete(interaction, current) if c.value != 'all']
        player_choices = await self.player_autocomplete(interaction, current)
        return (team_choices + player_choices)[:25]

    @mlb.command(name="standings", description="Get MLB standings by league, division, or wildcard")
    @app_commands.describe(query="Standings to display. Defaults to NL East.")
    @app_commands.choices(query=[
        app_commands.Choice(name="NL East", value="NL East"),
        app_commands.Choice(name="NL Central", value="NL Central"),
        app_commands.Choice(name="NL West", value="NL West"),
        app_commands.Choice(name="AL East", value="AL East"),
        app_commands.Choice(name="AL Central", value="AL Central"),
        app_commands.Choice(name="AL West", value="AL West"),
        app_commands.Choice(name="NL Wildcard", value="NL Wildcard"),
        app_commands.Choice(name="AL Wildcard", value="AL Wildcard"),
        app_commands.Choice(name="All Wildcards", value="Wildcard"),
        app_commands.Choice(name="National League (All)", value="NL"),
        app_commands.Choice(name="American League (All)", value="AL"),
        app_commands.Choice(name="All MLB Divisions", value="All"),
    ])
    async def standings(self, interaction: discord.Interaction, query: app_commands.Choice[str]):
        await interaction.response.defer()
        target = query.value if query else "NL East"
        result = await self._build_standings(target)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embeds, _ = result
        view = OptionView(self._standings_options(target), target, self._build_standings)
        view.message = await interaction.followup.send(embeds=embeds, view=view)

    @staticmethod
    def _standings_options(target: str) -> dict:
        """Buttons for the views related to the requested standings: the
        division asked for (if any), its league's wild card, and its league."""
        league = target[:2] if target[:2] in ("NL", "AL") else None
        if not league:
            return {"All": "All Divisions", "Wildcard": "All Wild Cards"}
        opts = {}
        if target not in (league, f"{league} Wildcard"):
            opts[target] = target
        opts[f"{league} Wildcard"] = f"{league} Wild Card"
        opts[league] = f"{league} (All)"
        return opts

    async def _build_standings(self, target: str):
        """Returns (embeds, None) or an error string."""
        try:
            groups = await self.bot.mlb_client.get_standings(None if target == "All" else target)
        except Exception as e:
            return f"Error fetching standings: {e}"
        if not groups:
            return "Could not find matching standings."
        is_wc = "wc" in target.lower() or "wild" in target.lower()
        embeds = [
            discord.Embed(
                title=grp.title,
                color=discord.Color.green(),
                description=f"```\n{grp.format_discord_code_block(is_wc=is_wc)}\n```",
            )
            for grp in groups
        ]
        return embeds[:10], None

    @mlb.command(name="matchup", description="Get career stats for a team's roster against a pitcher")
    @app_commands.describe(team="Team abbreviation or name", pitcher="Pitcher name")
    async def matchup(self, interaction: discord.Interaction, team: str, pitcher: str):

        await interaction.response.defer()
        try:
            data = await self.bot.mlb_client.get_matchup(team, pitcher)
            if not data or not data['matchups']:
                await interaction.followup.send(f"No career matchup data found for **{team}** hitters against **{pitcher}**.")
                return

            pitcher_name = data['pitcher']
            matchups = data['matchups']
            
            embed = discord.Embed(
                title=f"⚔️ Matchup: {team.upper()} vs {pitcher_name}",
                color=discord.Color.dark_red()
            )
            
            # Create Table
            header = "BATTER          PA   AVG    OPS  HR  SO\n"
            rows = []
            for m in matchups[:20]: # Show top 20 by PA
                name = m.batter_name[:14].ljust(14)
                pa = str(m.pa).rjust(3)
                avg = m.avg.rjust(5)
                ops = m.ops.rjust(6)
                hr = str(m.hr).rjust(3)
                so = str(m.so).rjust(3)
                rows.append(f"{name} {pa} {avg} {ops} {hr} {so}")
            
            table = f"```\n{header}{'='*40}\n" + "\n".join(rows) + "\n```"
            embed.description = table

            # Buckets
            hitter_owns = []
            pitcher_owns = []
            
            for m in matchups:
                if m.pa < 5: continue

                try:
                    ops_f = float(m.ops)
                except: ops_f = 0.0

                stat_parts = [f"{m.pa} PA", f"{m.h} H"]
                if m.d > 0: stat_parts.append(f"{m.d} 2B")
                if m.t > 0: stat_parts.append(f"{m.t} 3B")
                if m.hr > 0: stat_parts.append(f"{m.hr} HR")
                if m.bb > 0: stat_parts.append(f"{m.bb} BB")
                if m.so > 0: stat_parts.append(f"{m.so} SO")
                stats = f"({', '.join(stat_parts)})"

                if ops_f > 1.100:
                    hitter_owns.append(f"**{m.batter_name}** {stats}")
                elif ops_f < .500:
                    pitcher_owns.append(f"**{m.batter_name}** {stats}")
            
            if hitter_owns:
                embed.add_field(name="👑 Hitter Owns Pitcher", value="\n".join(hitter_owns[:5]), inline=False)
            if pitcher_owns:
                embed.add_field(name="🔒 Pitcher Owns Hitter", value="\n".join(pitcher_owns[:5]), inline=False)
                
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"Error fetching matchup: {e}")

    @matchup.autocomplete('pitcher')
    async def matchup_pitcher_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @matchup.autocomplete('team')
    async def matchup_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)


    @savant.command(name="arsenal", description="Get a pitcher's pitch arsenal breakdown from Savant")
    @app_commands.describe(player="Pitcher name", year="Year (e.g. 2025)")
    async def arsenal(self, interaction: discord.Interaction, player: str, year: str = None):

        await interaction.response.defer()
        try:
            data = await self.bot.mlb_client.get_pitch_arsenal(player, year=year)
            if not data:
                await interaction.followup.send(f"No pitch arsenal data found for **{player}**. They may not be a pitcher or may not have enough data.")
                return

            embed = discord.Embed(
                title=f"⚾ {data.year} Pitch Arsenal — {data.player_name} ({data.team})",
                color=discord.Color.dark_teal(),
                description=f"```\n{data.format_discord_code_block()}\n```"
            )
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"Error fetching arsenal: {e}")

    @arsenal.autocomplete('player')
    async def arsenal_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)


    @savant.command(name="game", description="Get Statcast exit velocity data for a team's game or a player's at-bats today")
    @app_commands.describe(
        query="Team abbreviation/name (shows last 5 batted balls) or player name (shows all their ABs)",
        date="A specific date (e.g. 4/7/26, yesterday, +2, -5)",
        spray_chart="For a team query, also attach a game-level spray chart of every batted ball (default: false)"
    )
    async def game(self, interaction: discord.Interaction, query: str, date: str = None, spray_chart: bool = False):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        # Try team first
        team_id = await self.bot.mlb_client.get_team_id(query)

        if team_id:
            feed = await self.bot.mlb_client.get_savant_game_feed(team_query=query, date=parsed_date)
            if not feed or not feed.get('exit_velocity'):
                await interaction.followup.send(f"No Statcast data found for **{query.upper()}** today.")
                return

            ev = feed['exit_velocity']
            is_final = feed['status'] == 'Final'
            if is_final:
                display = sorted(ev, key=lambda e: float(e.get('hit_speed') or 0), reverse=True)[:5]
            else:
                display = list(reversed(ev[-5:]))

            rows = []
            for e in display:
                batter   = e.get('batter_name', '')
                result   = e.get('result', '')
                speed    = e.get('hit_speed', '')
                dist     = e.get('hit_distance', '')
                angle    = e.get('hit_angle', '')
                xba      = e.get('xba', '')
                parks    = e.get('contextMetrics', {}).get('homeRunBallparks', '')
                last_name = batter.split(',')[0] if ',' in batter else batter.split()[-1] if batter else '?'
                rows.append({
                    'batter': last_name[:10],
                    'result': result[:10],
                    'ev':   str(speed) if speed else '-',
                    'dist': str(dist)  if dist  else '-',
                    'la':   str(angle) if angle else '-',
                    'xba':  str(xba)   if xba   else '-',
                    'pks':  str(parks) if parks else '-',
                })

            header = f"{'BATTER':<10} {'RESULT':<10} {'EV':>5} {'DIST':>4} {'LA':>4} {'xBA':>5} {'Pks':>3}"
            sep = '-' * len(header)
            lines = [header, sep]
            for r in rows:
                lines.append(f"{r['batter']:<10} {r['result']:<10} {r['ev']:>5} {r['dist']:>4} {r['la']:>4} {r['xba']:>5} {r['pks']:>3}")

            sb = feed.get('scoreboard', {})
            ls_teams = sb.get('linescore', {}).get('teams', {})
            xba_team = sb.get('stats', {}).get('exitVelocity', {}).get('xbaTeam', {})
            game_wpa = sb.get('stats', {}).get('wpa', {}).get('gameWpa', [])

            away, home = feed['away'], feed['home']
            scoreboard_lines = []
            if ls_teams:
                header_sb = f"{'TEAM':<4} {'R':>2} {'H':>2} {'E':>2} {'LOB':>3} {'XBA':>5} {'WP':>5}"
                scoreboard_lines.append(header_sb)
                scoreboard_lines.append('-' * len(header_sb))
                for side, abbr in (('away', away), ('home', home)):
                    t = ls_teams.get(side, {})
                    xba = xba_team.get(side, {}).get('xba', '-')
                    wp = '-'
                    if game_wpa:
                        last = game_wpa[-1]
                        raw = last['awayTeamWinProbability'] if side == 'away' else last['homeTeamWinProbability']
                        wp = str(int(round(raw)))
                    scoreboard_lines.append(
                        f"{abbr:<4} {t.get('runs',0):>2} {t.get('hits',0):>2} {t.get('errors',0):>2} "
                        f"{t.get('leftOnBase',0):>3} {xba:>5} {wp:>5}"
                    )

            label = "Top EV" if is_final else "Last 5 batted balls"
            savant_url = f"https://baseballsavant.mlb.com/gamefeed?gamePk={feed['game_pk']}"
            title = f"{'🏁' if is_final else '🔴'} {away} @ {home} — {label}"
            desc = ""
            if scoreboard_lines:
                desc += f"```python\n{chr(10).join(scoreboard_lines)}\n```\n"
            desc += f"```python\n{chr(10).join(lines)}\n```"
            desc += f"\n[Baseball Savant ↗]({savant_url})"
            embed = discord.Embed(title=title, description=desc, color=discord.Color.red())

            if spray_chart:
                spray_data = await self.bot.mlb_client.get_game_spray_chart_data(query, date=parsed_date)
                if spray_data:
                    loop = asyncio.get_event_loop()
                    img_buffer = await loop.run_in_executor(None, generate_game_spray_chart, spray_data)
                    filename = f"spraychart_{spray_data['away']}_{spray_data['home']}_{spray_data['game_pk']}.png"
                    embed.set_image(url=f"attachment://{filename}")
                    await interaction.followup.send(embed=embed, file=discord.File(fp=img_buffer, filename=filename))
                    return

            await interaction.followup.send(embed=embed)

        else:
            # Treat as player
            resolved = await self.bot.mlb_client.resolve_player(query)
            if not resolved:
                await interaction.followup.send(f"No matching team or player found for **{query}**.")
                return

            player_id = int(resolved['id'])
            player_name = resolved['name']

            feed = await self.bot.mlb_client.get_savant_game_feed(
                team_query=None, player_id=str(player_id), date=parsed_date
            )
            if not feed or not feed.get('exit_velocity'):
                await interaction.followup.send(f"No Statcast data found for **{player_name}** today.")
                return

            ev = [e for e in feed['exit_velocity'] if e.get('batter') == player_id]
            if not ev:
                await interaction.followup.send(f"No batted ball data found for **{player_name}** in today's game.")
                return

            header = f"{'INN':<6} {'RESULT':<12} {'EV':>5} {'DIST':>4} {'LA':>4} {'xBA':>5} {'Pks':>3}"
            sep = '-' * len(header)
            lines = [header, sep]
            for e in ev:
                inning = str(e.get('inning', ''))
                result = str(e.get('result', ''))[:12]
                speed  = e.get('hit_speed', '')
                dist   = e.get('hit_distance', '')
                angle  = e.get('hit_angle', '')
                xba    = e.get('xba', '')
                parks  = e.get('contextMetrics', {}).get('homeRunBallparks', '')
                pks    = str(parks) if parks else '-'
                lines.append(
                    f"{inning:<6} {result:<12} "
                    f"{str(speed) if speed else '-':>5} "
                    f"{str(dist) if dist else '-':>4} "
                    f"{str(angle) if angle else '-':>4} "
                    f"{str(xba) if xba else '-':>5} "
                    f"{pks:>3}"
                )

            savant_url = f"https://baseballsavant.mlb.com/gamefeed?gamePk={feed['game_pk']}"
            embed = discord.Embed(
                title=f"Statcast: {player_name} ({feed['away']} @ {feed['home']})",
                description=f"```python\n{chr(10).join(lines)}\n```\n[Baseball Savant ↗]({savant_url})",
                color=discord.Color.red()
            )
            await interaction.followup.send(embed=embed)

    @game.autocomplete('query')
    async def game_query_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        team_choices = await self.team_autocomplete(interaction, current)
        # team_autocomplete includes "All Teams" which isn't valid here — drop it
        team_choices = [c for c in team_choices if c.value != 'all']
        player_choices = await self.player_autocomplete(interaction, current)
        # Teams first, then players, capped at 25
        return (team_choices + player_choices)[:25]

    @savant.command(name="gamespray", description="Get a game-level spray chart for a team, or a player's batted balls in their game")
    @app_commands.describe(
        query="Team abbreviation/name (all batted balls, by team), or player name (hitter: their ABs; pitcher: balls allowed)",
        date="A specific date (e.g. 4/7/26, yesterday, +2, -5)",
        single_team="When querying a team, show only that team's batted balls, colored by outcome (default: both teams)"
    )
    async def gamespray(self, interaction: discord.Interaction, query: str, date: str = None, single_team: bool = False):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        team_id = await self.bot.mlb_client.get_team_id(query)

        if team_id:
            spray_data = await self.bot.mlb_client.get_game_spray_chart_data(team_query=query, date=parsed_date, single_team=single_team)
            if not spray_data:
                await interaction.followup.send(f"No Statcast data found for **{query.upper()}** today.")
                return
            if spray_data.get('player_name'):
                title = f"⚾ {spray_data['player_name']} — Batted Balls"
            else:
                title = f"⚾ {spray_data['away']} @ {spray_data['home']} — Spray Chart"
        else:
            resolved = await self.bot.mlb_client.resolve_player(query)
            if not resolved:
                await interaction.followup.send(f"No matching team or player found for **{query}**.")
                return
            spray_data = await self.bot.mlb_client.get_game_spray_chart_data(player_id=str(resolved['id']), date=parsed_date)
            if not spray_data:
                await interaction.followup.send(f"No batted-ball Statcast data found for **{resolved['name']}** today.")
                return
            role = "Batted Balls Allowed" if spray_data.get('is_pitcher') else "Batted Balls"
            title = f"⚾ {spray_data['player_name']} — {role}"

        loop = asyncio.get_event_loop()
        img_buffer = await loop.run_in_executor(None, generate_game_spray_chart, spray_data)
        filename = f"spraychart_{spray_data['away']}_{spray_data['home']}_{spray_data['game_pk']}.png"
        embed = discord.Embed(title=title, color=discord.Color.red())
        embed.set_image(url=f"attachment://{filename}")
        await interaction.followup.send(embed=embed, file=discord.File(fp=img_buffer, filename=filename))

    @gamespray.autocomplete('query')
    async def gamespray_query_ac(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        team_choices = await self.team_autocomplete(interaction, current)
        team_choices = [c for c in team_choices if c.value != 'all']
        player_choices = await self.player_autocomplete(interaction, current)
        return (team_choices + player_choices)[:25]

    @savant.command(name="leaders", description="Get Statcast leaderboards from Baseball Savant")
    @app_commands.describe(
        stat="Statcast metric to rank by",
        player_type="Batters or Pitchers",
        year="Year (e.g. 2025)",
        count="Number of players to show (default 10)"
    )
    @app_commands.choices(stat=[
        app_commands.Choice(name="Exit Velocity", value="exit_velocity_avg"),
        app_commands.Choice(name="Barrel %", value="barrel_batted_rate"),
        app_commands.Choice(name="Hard Hit %", value="hard_hit_percent"),
        app_commands.Choice(name="xBA", value="xba"),
        app_commands.Choice(name="xSLG", value="xslg"),
        app_commands.Choice(name="xwOBA", value="xwoba"),
        app_commands.Choice(name="K %", value="k_percent"),
        app_commands.Choice(name="BB %", value="bb_percent"),
        app_commands.Choice(name="Whiff %", value="whiff_percent"),
        app_commands.Choice(name="Chase Rate", value="chase_percent"),
        app_commands.Choice(name="Sprint Speed", value="sprint_speed"),
        app_commands.Choice(name="OAA", value="outs_above_average"),
        app_commands.Choice(name="Sweet Spot %", value="sweet_spot_percent"),
        app_commands.Choice(name="xERA", value="xera"),
        app_commands.Choice(name="Bat Speed", value="bat_speed"),
        app_commands.Choice(name="Swing Length", value="swing_length"),
    ])
    @app_commands.choices(player_type=[
        app_commands.Choice(name="Batters", value="batter"),
        app_commands.Choice(name="Pitchers", value="pitcher"),
    ])
    async def savant_leaders(self, interaction: discord.Interaction, stat: app_commands.Choice[str], player_type: app_commands.Choice[str] = None, year: str = None, count: int = 10):
        await interaction.response.defer()
        try:
            p_type = player_type.value if player_type else "batter"
            count = min(max(count, 1), 25)
            data = await self.bot.mlb_client.get_savant_leaderboard(stat.value, year=year, player_type=p_type, count=count)
            if not data:
                await interaction.followup.send(f"No Savant leaderboard data found for **{stat.name}**.")
                return

            embed = discord.Embed(
                title=f"📊 {data.title} ({p_type.title()}s)",
                color=discord.Color.gold(),
                description=f"```\n{data.format_discord_code_block()}\n```"
            )
            await interaction.followup.send(embed=embed)
        except Exception as e:
            await interaction.followup.send(f"Error fetching leaderboard: {e}")

    @mlb.command(name="stats", description="Get a player's season or career stats")
    @app_commands.describe(player="The player to search for")
    @app_commands.describe(year="A specific year or range (e.g. 2020-2023). Blank for most recent.")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank for default.")
    @app_commands.describe(career="Get career totals instead of a single season")
    @app_commands.describe(image="Show as a generated baseball-card style image instead of a text table")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching")
    ])
    async def stats(self, interaction: discord.Interaction, player: str, year: str = None, stat_type: app_commands.Choice[str] = None, career: bool = False, image: bool = False):

        await interaction.response.defer()

        s_type = stat_type.value if stat_type else None

        season_stats_list = await self.bot.mlb_client.get_player_season_stats(player, stat_type=s_type, year=year, career=career)

        if not season_stats_list:
            await interaction.followup.send("Could not find stats for that player.")
            return

        if image:
            await self._send_stat_cards(interaction, season_stats_list, league_label="MLB")
            return

        embed = discord.Embed(color=discord.Color.blue())

        first_stats = season_stats_list[0]
        display_team = first_stats.team_abbrev
        if not first_stats.is_career and first_stats.stats:
            teams = []
            for s in first_stats.stats:
                t = s.get('team')
                if t and t not in ['MLB', 'MiLB'] and t not in teams:
                    teams.append(t)
            if teams:
                display_team = "/".join(teams)

        if first_stats.is_career:
            years_str = f" ({first_stats.years})" if first_stats.years and first_stats.years != "Career" else ""
            if len(season_stats_list) > 1:
                embed.title = f"Career Stats for {first_stats.player_name}{years_str}"
            else:
                embed.title = f"Career {first_stats.stat_type.capitalize()} Stats for {first_stats.player_name}{years_str}"
        else:
            if len(season_stats_list) > 1:
                embed.title = f"{first_stats.years} Stats for {first_stats.player_name} ({display_team})"
            else:
                embed.title = f"{first_stats.years} {first_stats.stat_type.capitalize()} Stats for {first_stats.player_name} ({display_team})"
            
        description = f"{first_stats.info_line}\n\n"

        if first_stats.birth_date:
            try:
                now_et = et_now()
                bd = datetime.strptime(first_stats.birth_date, "%Y-%m-%d")
                if now_et.month == bd.month and now_et.day == bd.day:
                    description += "🎂 Happy Birthday 🎂\n\n"
            except Exception:
                pass

        for st in season_stats_list:
            if len(season_stats_list) > 1:
                prefix = "Career " if st.is_career else f"{st.years} "
                description += f"*{prefix}{st.stat_type.capitalize()}*\n"
            description += f"```python\n{st.format_discord_code_block()}\n```\n"

        embed.description = description.strip()
        if first_stats.headshot_url:
            embed.set_thumbnail(url=first_stats.headshot_url)
        
        await interaction.followup.send(embed=embed)

    @stats.autocomplete('player')
    async def stats_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)


    # (value, display name) for the splits autocomplete — grouped options are
    # listed directly above their single counterparts so they're seen first.
    # Too many entries for a static choices dropdown (25 max), so split uses
    # autocomplete instead.
    _SPLIT_OPTIONS = [
        ("grp_hand", "vs L / vs R (grouped)"),
        ("vl", "vs Left"),
        ("vr", "vs Right"),
        ("grp_homeaway", "Home / Away (grouped)"),
        ("h", "Home"),
        ("a", "Away"),
        ("grp_daynight", "Day / Night (grouped)"),
        ("d", "Day"),
        ("n", "Night"),
        ("grp_allstar", "Pre / Post All-Star (grouped)"),
        ("preas", "Pre All-Star"),
        ("posas", "Post All-Star"),
        ("grp_count", "Ahead / Behind in Count (grouped)"),
        ("ac", "Ahead in Count"),
        ("bc", "Behind in Count"),
        ("grp_role", "As Starter / As Reliever (grouped)"),
        ("sp", "As Starter"),
        ("rp", "As Reliever"),
        ("all_baserunners", "Baserunners (Empty/On/RISP/Loaded)"),
        ("risp", "RISP"),
        ("risp2", "RISP w/ 2 Outs"),
        ("all_score", "Score State (Ahead/Tied/Behind)"),
        ("all_order", "Batting Order (1st-9th)"),
        ("2s", "Two Strikes"),
        ("lc", "Late & Close"),
        ("all_months", "Month by Month"),
        ("all_positions", "Fielding Positions"),
        ("3", "March"), ("4", "April"), ("5", "May"), ("6", "June"),
        ("7", "July"), ("8", "August"), ("9", "September"), ("10", "October"),
        ("all_innings", "Inning by Inning"),
        ("i01", "1st Inning"), ("i02", "2nd Inning"), ("i03", "3rd Inning"),
        ("i04", "4th Inning"), ("i05", "5th Inning"), ("i06", "6th Inning"),
        ("i07", "7th Inning"), ("i08", "8th Inning"), ("i09", "9th Inning"),
        ("ix", "Extra Innings"),
        ("ig07", "7th Inning or Later"), ("ig08", "8th Inning or Later"), ("ig09", "9th Inning or Later"),
    ]
    _SPLIT_NAMES = {v: n for v, n in _SPLIT_OPTIONS}

    @mlb.command(name="splits", description="Get a player's stat splits for a season")
    @app_commands.describe(player="The player to search for")
    @app_commands.describe(split="The stat split to view")
    @app_commands.describe(split2="Optional second split to display alongside the first")
    @app_commands.describe(year="Season year (default: current year), or 'career' for all seasons")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank for default.")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching"),
    ])
    async def splits(self, interaction: discord.Interaction, player: str, split: str, split2: str = None, year: str = None, stat_type: app_commands.Choice[str] = None):
        await interaction.response.defer()

        s_type = stat_type.value if stat_type else None

        if split not in self._SPLIT_NAMES or (split2 is not None and split2 not in self._SPLIT_NAMES):
            await interaction.followup.send("Unknown split — pick one from the autocomplete suggestions.")
            return

        if split2:
            results = await asyncio.gather(
                self.bot.mlb_client.get_player_splits(player, split, year=year, stat_type=s_type),
                self.bot.mlb_client.get_player_splits(player, split2, year=year, stat_type=s_type),
            )
            r1, r2 = results
            if not r1 or not r2:
                await interaction.followup.send("Could not find stats for that player.")
                return
            s1, s2 = r1[0], r2[0]
            if s1.info_message:
                await interaction.followup.send(s1.info_message)
                return
            if s2.info_message:
                await interaction.followup.send(s2.info_message)
                return
            _split_short = {
                "vl": "vL", "vr": "vR", "h": "Home", "a": "Away",
                "d": "Day", "n": "Night", "risp": "RISP", "risp2": "RISP2",
                "preas": "PreAS", "posas": "PostAS", "all_months": "Month",
                "all_positions": "Pos", "2s": "2Strk", "lc": "L&C",
                "ac": "Ahead", "bc": "Behind",
                "3": "Mar", "4": "Apr", "5": "May", "6": "Jun",
                "7": "Jul", "8": "Aug", "9": "Sep", "10": "Oct",
                "all_innings": "Inning",
                "i01": "1st", "i02": "2nd", "i03": "3rd", "i04": "4th", "i05": "5th",
                "i06": "6th", "i07": "7th", "i08": "8th", "i09": "9th", "ix": "Extra",
                "ig07": "7th+", "ig08": "8th+", "ig09": "9th+",
            }
            label1 = self._SPLIT_NAMES.get(split, split)
            label2 = self._SPLIT_NAMES.get(split2, split2)
            row1 = dict(s1.stats[0]); row1['split'] = _split_short.get(split, label1)
            row2 = dict(s2.stats[0]); row2['split'] = _split_short.get(split2, label2)
            combined = dataclasses.replace(s1, stats=[row1, row2])
            embed = discord.Embed(color=discord.Color.blue())
            embed.title = f"{s1.years} {label1} / {label2} {s1.stat_type.capitalize()} — {s1.player_name} ({s1.team_abbrev})"
            embed.description = f"{s1.info_line}\n\n```python\n{combined.format_discord_code_block()}\n```"
            if s1.headshot_url:
                embed.set_thumbnail(url=s1.headshot_url)
            await interaction.followup.send(embed=embed)
            return

        result_list = await self.bot.mlb_client.get_player_splits(player, split, year=year, stat_type=s_type)

        if not result_list:
            await interaction.followup.send("Could not find stats for that player.")
            return

        stats = result_list[0]

        if stats.info_message:
            await interaction.followup.send(stats.info_message)
            return

        split_label = self._SPLIT_NAMES.get(split, split)
        embed = discord.Embed(color=discord.Color.blue())
        embed.title = f"{stats.years} {split_label} {stats.stat_type.capitalize()} — {stats.player_name} ({stats.team_abbrev})"
        embed.description = f"{stats.info_line}\n\n```python\n{stats.format_discord_code_block()}\n```"
        if stats.headshot_url:
            embed.set_thumbnail(url=stats.headshot_url)

        await interaction.followup.send(embed=embed)

    @splits.autocomplete('player')
    async def splits_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    async def _split_autocomplete(self, interaction: discord.Interaction, current: str):
        cur = current.lower()
        matches = [
            app_commands.Choice(name=name, value=value)
            for value, name in self._SPLIT_OPTIONS
            if cur in name.lower() or cur in value.lower()
        ]
        return matches[:25]

    @splits.autocomplete('split')
    async def splits_split_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._split_autocomplete(interaction, current)

    @splits.autocomplete('split2')
    async def splits_split2_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self._split_autocomplete(interaction, current)


    @mlb.command(name="last", description="Get a player's stats over their last N games or last N days")
    @app_commands.describe(player="The player to search for")
    @app_commands.describe(games="Number of recent games to aggregate (default 10, max 50). Multiple spans separated by / (e.g. 5/10/20)")
    @app_commands.describe(days="Number of recent days to aggregate (overrides games if provided). Multiple spans separated by / (e.g. 7/14/30)")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank for default.")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching")
    ])
    async def last_games(self, interaction: discord.Interaction, player: str, games: str = "10", days: str = None, stat_type: app_commands.Choice[str] = None):
        await self._send_player_last(interaction, player, games, days, stat_type, milb=False)

    @staticmethod
    def _parse_span_list(raw: str, max_val: int) -> List[int]:
        vals = []
        for part in str(raw).split('/'):
            part = part.strip()
            if not part:
                continue
            try:
                n = int(part)
            except ValueError:
                continue
            n = max(1, min(max_val, n))
            if n not in vals:
                vals.append(n)
        return vals

    LAST_SPAN_OPTIONS = {
        "5G": "5 games", "10G": "10 games", "20G": "20 games",
        "7D": "7 days", "14D": "14 days", "30D": "30 days",
    }

    async def _send_player_last(self, interaction: discord.Interaction, player: str, games: str, days, stat_type, milb: bool):
        await interaction.response.defer()
        s_type = stat_type.value if stat_type else None
        result = await self._build_player_last(player, games, days, s_type, milb)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, _ = result

        # Highlight the matching button when a single span was asked for
        spans = self._parse_span_list(days, 365) if days else (self._parse_span_list(games, 50) or [10])
        current = f"{spans[0]}{'D' if days else 'G'}" if len(spans) == 1 else ""

        async def render(key):
            n = key[:-1]
            if key.endswith("D"):
                return await self._build_player_last(player, "10", n, s_type, milb)
            return await self._build_player_last(player, n, None, s_type, milb)

        view = OptionView(self.LAST_SPAN_OPTIONS, current, render)
        view.message = await interaction.followup.send(embed=embed, view=view)

    async def _build_player_last(self, player: str, games: str, days, s_type, milb: bool):
        """Returns (embed, None) or an error string."""
        is_days = bool(days)
        spans = self._parse_span_list(days, 365) if is_days else (self._parse_span_list(games, 50) or [10])

        if not spans:
            return "Please provide a valid number of games or days."

        per_span_results = await asyncio.gather(*(
            self.bot.mlb_client.get_player_last_games(
                player,
                num_games=(10 if is_days else n),
                stat_type=s_type,
                milb=milb,
                days=(n if is_days else None),
            )
            for n in spans
        ))

        if not any(per_span_results):
            return "Could not find stats for that player."

        if len(spans) == 1:
            stats_list = per_span_results[0]
        else:
            by_stat_type = {}
            for n, stats_for_span in zip(spans, per_span_results):
                for st in stats_for_span or []:
                    by_stat_type.setdefault(st.stat_type, []).append((n, st))

            unit = "D" if is_days else "G"
            stats_list = []
            for stat_type_key, items in by_stat_type.items():
                rows = []
                for n, st in items:
                    if st.stats:
                        row = dict(st.stats[0])
                        row['split'] = f"{n}{unit}"
                        rows.append(row)
                base = items[0][1]
                spans_str = "/".join(str(n) for n, _ in items)
                period_label = f"Last {spans_str} {'Days' if is_days else 'Games'}"
                if rows:
                    stats_list.append(dataclasses.replace(base, stats=rows, years=period_label))
                else:
                    stats_list.append(dataclasses.replace(base, years=period_label))

        if not stats_list:
            return "Could not find stats for that player."

        embed = discord.Embed(color=discord.Color.blue())

        first_stats = stats_list[0]
        period_label = first_stats.years  # e.g. "Last 10 Games" or "Last 5/10/20 Games"
        if len(stats_list) > 1:
            embed.title = f"{period_label} for {first_stats.player_name} ({first_stats.team_abbrev})"
        else:
            embed.title = f"{period_label} {first_stats.stat_type.capitalize()} for {first_stats.player_name} ({first_stats.team_abbrev})"

        description = f"{first_stats.info_line}\n\n"
        for st in stats_list:
            if len(stats_list) > 1:
                description += f"*{st.stat_type.capitalize()}*\n"
            description += f"```python\n{st.format_discord_code_block()}\n```\n"

        embed.description = description.strip()
        if first_stats.headshot_url:
            embed.set_thumbnail(url=first_stats.headshot_url)

        return embed, None

    @last_games.autocomplete('player')
    async def last_games_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)


    @mlb.command(name="compare", description="Compare multiple players' stats side-by-side")
    @app_commands.describe(players="Player names separated by / (e.g. soto/abrams/wood)")
    @app_commands.describe(year="A specific year (e.g. 2023). Leave blank for current.")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank to auto-detect.")
    @app_commands.describe(career="Compare career totals instead of a single season")
    @app_commands.describe(image="Show as a generated image with headshots instead of a text table (2 players only)")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching")
    ])
    async def compare(self, interaction: discord.Interaction, players: str, year: str = None, stat_type: app_commands.Choice[str] = None, career: bool = False, image: bool = False):
        await interaction.response.defer()

        player_names = [p.strip() for p in players.split('/') if p.strip()]
        if len(player_names) < 2:
            await interaction.followup.send("Please provide at least 2 players separated by `/` (e.g. `soto/abrams`).")
            return
        if image and len(player_names) != 2:
            await interaction.followup.send("Image mode only supports comparing exactly 2 players.")
            return

        s_type = stat_type.value if stat_type else None
        result = await self.bot.mlb_client.get_compare_stats(player_names, stat_type=s_type, year=year, career=career)


        if not result:
            await interaction.followup.send("Could not find stats for those players.")
            return

        if image:
            image_rows = result.image_rows()
            if not image_rows:
                await interaction.followup.send("Could not find comparable stats for those players.")
                return

            r1, r2 = result.rows
            p1_label = r1.get('full_name', r1.get('name', '?'))
            p2_label = r2.get('full_name', r2.get('name', '?'))

            async def _fetch_headshot(player_id):
                if not player_id:
                    return None
                try:
                    session = await self.bot.mlb_client.get_session()
                    async with session.get(player_headshot_url(player_id)) as resp:
                        if resp.status == 200:
                            return await resp.read()
                except Exception:
                    pass
                return None

            p1_headshot, p2_headshot = await asyncio.gather(
                _fetch_headshot(r1.get('id')),
                _fetch_headshot(r2.get('id')),
            )

            year_str = "Career" if career else (year or str(datetime.now().year))
            buf = generate_compare_stats_image(
                p1_label, p2_label,
                year_str, result.stat_type,
                image_rows,
                p1_team=r1.get('team'), p2_team=r2.get('team'),
                p1_headshot=p1_headshot, p2_headshot=p2_headshot,
            )
            embed = discord.Embed(title=result.title, color=discord.Color.blue())
            embed.set_image(url="attachment://compare.png")
            if result.errors:
                embed.set_footer(text="\n".join(result.errors))
            await interaction.followup.send(embed=embed, file=discord.File(buf, filename="compare.png"))
            return

        embed = discord.Embed(color=discord.Color.blue())
        embed.title = result.title

        desc = f"```python\n{result.format_discord_code_block()}\n```"
        if result.errors:
            desc += "\n" + "\n".join(f"⚠️ {e}" for e in result.errors)

        embed.description = desc
        await interaction.followup.send(embed=embed)

    @milb.command(name="stats", description="Get a minor league player's season or career stats")
    @app_commands.describe(player="The minor league player to search for")
    @app_commands.describe(year="A specific year (e.g. 2023). Leave blank for most recent.")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank for default.")
    @app_commands.describe(career="Get career totals instead of a single season")
    @app_commands.describe(image="Show as a generated baseball-card style image instead of a text table")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching")
    ])
    async def milb_stats(self, interaction: discord.Interaction, player: str, year: str = None, stat_type: app_commands.Choice[str] = None, career: bool = False, image: bool = False):
        await interaction.response.defer()
        s_type = stat_type.value if stat_type else None
        season_stats_list = await self.bot.mlb_client.get_player_season_stats(player, stat_type=s_type, year=year, career=career, milb=True)

        if not season_stats_list:
            await interaction.followup.send("Could not find stats for that minor league player.")
            return

        if image:
            await self._send_stat_cards(interaction, season_stats_list, league_label="MiLB")
            return

        embed = discord.Embed(color=discord.Color.blue())
        first_stats = season_stats_list[0]
        display_team = first_stats.team_abbrev
        if not first_stats.is_career and first_stats.stats:
            teams = [s.get('team') for s in first_stats.stats if s.get('team') and s.get('team') not in ['MLB', 'MiLB']]
            if teams:
                display_team = "/".join(dict.fromkeys(teams))
                
        if first_stats.parent_org_abbrev:
            level_str = f" {first_stats.level_abbrev}" if first_stats.level_abbrev else ""
            display_team = f"{display_team} - {first_stats.parent_org_abbrev}{level_str}"
        elif first_stats.level_abbrev:
            display_team = f"{display_team} ({first_stats.level_abbrev})"

        years_str = f" ({first_stats.years})" if first_stats.years and first_stats.years != "Career" else ""
        embed.title = f"{'Career' if first_stats.is_career else first_stats.years} Stats for {first_stats.player_name}{years_str if first_stats.is_career else ' (' + display_team + ')'}"
            
        description = f"{first_stats.info_line}\n\n"
        for st in season_stats_list:
            if len(season_stats_list) > 1:
                description += f"*{'Career ' if st.is_career else st.years + ' '}{st.stat_type.capitalize()}*\n"
            description += f"```python\n{st.format_discord_code_block()}\n```\n"
            
        embed.description = description.strip()
        if first_stats.headshot_url:
            embed.set_thumbnail(url=first_stats.headshot_url)
        await interaction.followup.send(embed=embed)

    @milb_stats.autocomplete('player')
    async def milb_stats_player_autocomplete(self, interaction: discord.Interaction, current: str):
        if len(current) < 3: return []
        players = await self.bot.mlb_client.search_players(current, milb=True)
        affiliates = getattr(self.bot, 'favorite_team_affiliates', [])
        fav_name = getattr(self.bot, 'favorite_team_name', None)
        fav_choices, other_choices = [], []
        for p in players:
            team, name = p.get('name_display_club', 'Unknown'), p.get('name', 'Unknown')
            choice = app_commands.Choice(name=f"{name} ({team})"[:100], value=str(p.get('id', '')))
            team_lower = team.lower()
            is_fav = (fav_name and fav_name in team_lower) or any(aff in team_lower for aff in affiliates)
            fav_choices.append(choice) if is_fav else other_choices.append(choice)
        return (fav_choices + other_choices)[:25]

    @milb.command(name="line", description="Get a minor league player's stat line for today or a specific date")
    @app_commands.describe(player="The minor league player to search for")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def milb_line(self, interaction: discord.Interaction, player: str, date: str = None):
        await self._send_player_line(interaction, player, date, milb=True)


    @milb_line.autocomplete('player')
    async def milb_line_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.milb_stats_player_autocomplete(interaction, current)

    @milb.command(name="abs", description="Get a minor league player's at-bats and video highlights")
    @app_commands.describe(player="The minor league player to search for")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    async def milb_abs(self, interaction: discord.Interaction, player: str, date: str = None):
        await self._send_player_abs(interaction, player, date, milb=True)

    @milb_abs.autocomplete('player')
    async def milb_abs_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.milb_stats_player_autocomplete(interaction, current)

    @milb.command(name="log", description="Get a minor league player's last N games stat log")
    @app_commands.describe(player="The minor league player to search for", games="Number of games to show (default: 5)", date="Show N games on or before this date (e.g. 4/7/26, yesterday)")
    async def milb_log(self, interaction: discord.Interaction, player: str, games: int = 5, date: str = None):
        await self._send_player_log(interaction, player, games, date, milb=True)

    @milb_log.autocomplete('player')
    async def milb_log_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.milb_stats_player_autocomplete(interaction, current)

    @milb.command(name="last", description="Get a minor league player's aggregated stats over their last N games or last N days")
    @app_commands.describe(player="The minor league player to search for")
    @app_commands.describe(games="Number of recent games to aggregate (default 10, max 50). Multiple spans separated by / (e.g. 5/10/20)")
    @app_commands.describe(days="Number of recent days to aggregate (overrides games if provided). Multiple spans separated by / (e.g. 7/14/30)")
    @app_commands.describe(stat_type="Hitting or Pitching. Leave blank for default.")
    @app_commands.choices(stat_type=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching")
    ])
    async def milb_last(self, interaction: discord.Interaction, player: str, games: str = "10", days: str = None, stat_type: app_commands.Choice[str] = None):
        await self._send_player_last(interaction, player, games, days, stat_type, milb=True)

    @milb_last.autocomplete('player')
    async def milb_last_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.milb_stats_player_autocomplete(interaction, current)

    @milb.command(name="score", description="Get MiLB scores for a team or all affiliates of an MLB org")
    @app_commands.describe(team="MLB org (e.g. WSH) for all affiliates, or a MiLB team name/abbrev")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, -1)")
    @app_commands.describe(level="Filter by level (only applies to org affiliate view)")
    @app_commands.choices(level=[
        app_commands.Choice(name="Triple-A", value="aaa"),
        app_commands.Choice(name="Double-A", value="aa"),
        app_commands.Choice(name="High-A", value="a+"),
        app_commands.Choice(name="Single-A", value="a"),
    ])
    async def milb_score(self, interaction: discord.Interaction, team: str, date: str = None, level: app_commands.Choice[str] = None):
        await interaction.response.defer()
        parsed_date = parse_date(date) if date else None
        level_filter = level.value if level else None

        games, label = await self.bot.mlb_client.get_milb_games(team, date=parsed_date, level_filter=level_filter)

        if not games:
            if not label:
                await interaction.followup.send(f"Could not find a team matching \"{team}\".")
            else:
                await interaction.followup.send(f"No games found for {label}.")
            return

        def game_name(game) -> str:
            level_tag = f"[{game.level}] " if game.level else ""
            if game.abstract_state == "Live":
                return f"🔴 {level_tag}{game.away.abbreviation} @ {game.home.abbreviation} - {game.status}"
            elif game.abstract_state == "Final":
                final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
                return f"🏁 {level_tag}{game.away.abbreviation} @ {game.home.abbreviation} - {final_str}"
            else:
                return f"🗓️ {level_tag}{game.away.abbreviation} @ {game.home.abbreviation} - {game.status}"

        title = f"MiLB Scores — {label}"
        if parsed_date:
            title += f" ({parsed_date})"
        if level:
            title += f" ({level.name})"

        if len(games) == 1:
            game = games[0]
            value = f"```python\n{game.format_score_line()}\n```"
            last_play = game.format_last_play()
            if last_play:
                value += f"\n{last_play}"
            embed = discord.Embed(title=game_name(game), description=value, color=discord.Color.blue())
            await interaction.followup.send(embed=embed)
            return

        current_embed = discord.Embed(title=title, color=discord.Color.blue())
        embeds = []
        for game in games:
            name = game_name(game)
            value = f"```python\n{game.format_score_line()}\n```"
            last_play = game.format_last_play()
            if last_play:
                value += f"\n{last_play}"
            if len(current_embed.fields) >= 25 or len(current_embed) + len(name) + len(value) > 5900:
                embeds.append(current_embed)
                current_embed = discord.Embed(title=f"{title} (Cont.)", color=discord.Color.blue())
            current_embed.add_field(name=name, value=value, inline=False)

        embeds.append(current_embed)
        await interaction.followup.send(embeds=embeds)

    @milb_score.autocomplete('team')
    async def milb_score_team_autocomplete(self, interaction: discord.Interaction, current: str):
        session = await self.bot.mlb_client.get_session()
        query = current.lower().strip()

        # Build pinned entries from configured favorite team (if any)
        raw_pins = getattr(self.bot, 'favorite_team_milb_pins', [])
        PINNED = [app_commands.Choice(name=p['name'], value=p['value']) for p in raw_pins]
        pinned_ids = {int(c.value) for c in PINNED if c.value.isdigit()}

        if not query:
            choices = list(PINNED)
        else:
            choices = [c for c in PINNED if query in c.name.lower()]

        async with session.get(f"{self.bot.mlb_client.BASE_URL}/teams?sportId=1") as resp:
            mlb_data = await resp.json()
        for t in mlb_data.get('teams', []):
            if t['id'] in pinned_ids:
                continue
            abbrev = t.get('abbreviation', '')
            name = t.get('name', '')
            team_name = t.get('teamName', name)
            if not query or query in abbrev.lower() or query in name.lower():
                choices.append(app_commands.Choice(name=f"{abbrev} — {team_name} (All Affiliates)", value=str(t['id'])))
            if len(choices) >= 15:
                break

        if len(choices) < 25:
            season = str(datetime.now().year)
            async with session.get(f"{self.bot.mlb_client.BASE_URL}/teams?sportIds=11,12,13,14,15&season={season}") as resp:
                milb_data = await resp.json()
            for t in milb_data.get('teams', []):
                if t['id'] in pinned_ids:
                    continue
                abbrev = t.get('abbreviation', '')
                name = t.get('name', '')
                sport = t.get('sport', {}).get('name', '')
                if not query or query in abbrev.lower() or query in name.lower():
                    choices.append(app_commands.Choice(name=f"{abbrev} — {name} ({sport})", value=str(t['id'])))
                if len(choices) >= 25:
                    break

        return choices[:25]

    @milb.command(name="box", description="Get the box score for a MiLB team's game")
    @app_commands.describe(team="Team name or affiliate abbreviation (e.g. wsh, wilmington, blue rocks)", date="A specific date (e.g. 4/7/26, yesterday). Leave blank for today.")
    @app_commands.describe(part="Which part of the box score to show")
    @app_commands.choices(part=[
        app_commands.Choice(name="All", value="all"),
        app_commands.Choice(name="Batting", value="batting"),
        app_commands.Choice(name="Pitching", value="pitching"),
        app_commands.Choice(name="Notes and Info", value="notes_info"),
    ])
    async def milb_box(self, interaction: discord.Interaction, team: str, date: str = None, part: app_commands.Choice[str] = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)
        team_id = int(team) if team.isdigit() else None
        if not team_id:
            await interaction.followup.send("Could not find that team. Use the autocomplete to select a team.")
            return

        box = await self.bot.mlb_client.get_milb_box_score(team_id, date=parsed_date)
        if not box:
            await interaction.followup.send("Could not find a game for that team/date.")
            return

        embed = discord.Embed(title=box.title, color=discord.Color.blue())
        show_part = part.value if part else "batting"

        desc = ""
        if show_part in ["all", "batting"]:
            desc += f"**{box.team_name} Batting**\n```python\n{box.format_batting()}\n```\n"
        if show_part in ["all", "pitching"]:
            desc += f"**{box.team_name} Pitching**\n```python\n{box.format_pitching()}\n```\n"
        if show_part == "notes_info":
            desc += "No batting/pitching stats requested."

        if len(desc) > 4096:
            embed.description = desc[:4093] + "..."
        else:
            embed.description = desc.strip()

        if show_part in ["all", "notes_info"]:
            notes = box.format_notes()
            if notes:
                embed.add_field(name="Notes", value=notes[:1024], inline=False)
            info = box.format_game_info()
            if info:
                embed.add_field(name="Game Info", value=info[:1024], inline=False)

        if box.game_date:
            embed.set_footer(text=box.game_date)

        await interaction.followup.send(embed=embed)

    @milb_box.autocomplete('team')
    async def milb_box_team_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        if not current or len(current) < 2:
            return []
        teams = await self.bot.mlb_client.get_milb_teams()
        q = current.lower()
        matches = []
        for t in teams:
            name_lower = t['name'].lower()
            abbrev_lower = t['abbreviation'].lower()
            parent_name_lower = t['parent_name'].lower()
            parent_abbrev_lower = t['parent_abbrev'].lower()
            if (q in name_lower or q in abbrev_lower or
                    q in parent_name_lower or q in parent_abbrev_lower):
                label = f"{t['name']} ({t['parent_abbrev']} - {t['level']})"
                matches.append(app_commands.Choice(name=label[:100], value=str(t['id'])))
        return matches[:25]

    async def _send_player_abs(self, interaction: discord.Interaction, player: str, date: str, milb: bool, edit_original: bool = False):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        stats_list = await self.bot.mlb_client.get_player_game_stats(player, date=parsed_date, milb=milb, include_abs=True)

        if not stats_list:
            await interaction.followup.send("Could not find stats for that player.")
            return

        embeds = []
        for i, stats in enumerate(stats_list, 1):
            embed = discord.Embed(color=discord.Color.blue())
            
            if len(stats_list) == 1:
                embed.title = f"{stats.player_name} ({stats.team_abbrev}) {stats.date} {'vs' if stats.is_home else '@'} {stats.opp_abbrev}"
            else:
                embed.title = f"{stats.player_name} ({stats.team_abbrev}) - {stats.date} (Game {i}: {'vs' if stats.is_home else '@'} {stats.opp_abbrev})"
                
            if stats.headshot_url:
                embed.set_thumbnail(url=stats.headshot_url)
                
            desc = f"```python\n{stats.format_discord_code_block()}\n```\n"
            
            if stats.at_bats:
                desc += "### Play-by-Play\n"
                for ab in stats.at_bats:
                    if not ab.is_complete:
                        desc += f"**{ab.inning.title()}:** Currently at bat.\n\n"
                        continue
                        
                    scoring = "__" if ab.is_scoring else ""
                    ab_text = f"**{ab.inning.title()}:** {scoring}With **{ab.pitcher_name}** pitching, {ab.description}{scoring}"
                    
                    if ab.pitch_data or ab.statcast_data:
                        extras = " | ".join(filter(None, [ab.pitch_data, ab.statcast_data]))
                        ab_text += f" *({extras})*"
                        
                    desc += ab_text + "\n"
                    
                    if ab.video_url:
                        desc += f"> [🎥 **{ab.video_blurb}**]({ab.video_url})\n"
                        
                    desc += "\n"
                    
            if len(desc) > 4096:
                desc = desc[:4093] + "..."
                
            embed.description = desc.strip()
            embeds.append(embed)
            
        # Create a view with inning labels for each AB
        view = None
        all_abs = []
        for s in stats_list:
            if s.at_bats:
                all_abs.extend(s.at_bats)
        
        if all_abs and not milb:
            inning_labels = []
            inning_counts = {}
            # First pass: count innings
            for ab in all_abs:
                parts = ab.inning.lower().split()
                if len(parts) >= 2:
                    side, num = parts[0], parts[1]
                    emoji = "🔺" if side == "top" else "🔻"
                    key = f"{emoji}{num}"
                    inning_counts[key] = inning_counts.get(key, 0) + 1
            
            # Second pass: generate final strings
            current_counts = {}
            for ab in all_abs:
                parts = ab.inning.lower().split()
                if len(parts) >= 2:
                    side, num = parts[0], parts[1]
                    emoji = "🔺" if side == "top" else "🔻"
                    key = f"{emoji}{num}"
                    if inning_counts.get(key, 0) > 1:
                        current_counts[key] = current_counts.get(key, 0) + 1
                        inning_labels.append(f"{key}-{current_counts[key]}")
                    else:
                        inning_labels.append(key)
                else:
                    inning_labels.append(f"AB {len(inning_labels)+1}")

            view = PitchPlotView(self, stats_list[0].player_id, stats_list[0].date, inning_labels)


        kwargs = {"embeds": embeds}
        if view is not None:
            kwargs["view"] = view
        if edit_original:
            msg = await interaction.edit_original_response(**kwargs)
        else:
            msg = await interaction.followup.send(**kwargs)
        if view is not None:
            view.message = msg



    DIVISION_TEAMS = {
        'nle': {'WSH', 'NYM', 'ATL', 'PHI', 'MIA'},
        'nlc': {'CHC', 'MIL', 'STL', 'CIN', 'PIT'},
        'nlw': {'LAD', 'SD', 'SF', 'ARI', 'COL'},
        'ale': {'NYY', 'BOS', 'BAL', 'TB', 'TOR'},
        'alc': {'CLE', 'MIN', 'DET', 'CWS', 'KC'},
        'alw': {'HOU', 'SEA', 'TEX', 'LAA', 'ATH'},
    }
    DIVISION_TEAMS['nl'] = DIVISION_TEAMS['nle'] | DIVISION_TEAMS['nlc'] | DIVISION_TEAMS['nlw']
    DIVISION_TEAMS['al'] = DIVISION_TEAMS['ale'] | DIVISION_TEAMS['alc'] | DIVISION_TEAMS['alw']

    @mlb.command(name="score", description="Get today's MLB games or a specific team's game")
    @app_commands.describe(team="The team abbreviation or name (e.g. wsh, lad). Use 'all' for everyone.")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, +2, -5)")
    @app_commands.describe(live="Only show games currently in progress")
    @app_commands.describe(division="Filter by division or league")

    @app_commands.choices(division=[
        app_commands.Choice(name="NL East", value="nle"),
        app_commands.Choice(name="NL Central", value="nlc"),
        app_commands.Choice(name="NL West", value="nlw"),
        app_commands.Choice(name="AL East", value="ale"),
        app_commands.Choice(name="AL Central", value="alc"),
        app_commands.Choice(name="AL West", value="alw"),
        app_commands.Choice(name="National League", value="nl"),
        app_commands.Choice(name="American League", value="al"),
    ])
    async def score(self, interaction: discord.Interaction, team: str, date: str = None, live: bool = False, division: app_commands.Choice[str] = None):
        # Defer the response immediately. The MLB API might take longer than 3 seconds to respond.
        await interaction.response.defer()

        # Handle "all" -> None
        team_query = team
        if team_query.lower() == "all":
            team_query = None

        # Parse the date if provided
        parsed_date = parse_date(date)

        # Fetch the games using our new async API client
        games = await self.bot.mlb_client.get_todays_games(team_query=team_query, date=parsed_date)

        if live:
            games = [g for g in games if g.abstract_state == "Live"]

        if division:
            div_teams = self.DIVISION_TEAMS.get(division.value, set())
            games = [g for g in games if g.away.abbreviation in div_teams or g.home.abbreviation in div_teams]

        if games:
            embeds = []

            def game_name(game) -> str:
                """Short form used as field headers in the multi-game list."""
                if game.abstract_state == "Live":
                    return f"🔴 {game.away.abbreviation} @ {game.home.abbreviation} - {game.status}"
                elif game.abstract_state == "Final":
                    final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
                    return f"🏁 {game.away.abbreviation} @ {game.home.abbreviation} - {final_str}"
                else:
                    return f"🗓️ {game.away.abbreviation} @ {game.home.abbreviation} - {game.status}"

            def game_title(game) -> str:
                """Full-name form used as the single-game embed title."""
                matchup = f"{game.away.name} @ {game.home.name}"
                if game.abstract_state == "Live":
                    return f"🔴 {game.status} — {matchup}"
                elif game.abstract_state == "Final":
                    final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
                    return f"🏁 {final_str} — {matchup}"
                else:
                    return f"🗓️ {game.status} — {matchup}"

            if len(games) == 1:
                game = games[0]
                value = f"```python\n{game.format_score_line()}\n```"
                if game.is_neutral_site():
                    value += f"\n📍 {game.venue_label()}"
                last_play = game.format_last_play()
                if last_play:
                    value += f"\n{last_play}"

                if game.abstract_state != "Preview":
                    performers = await self.bot.mlb_client.get_game_top_performers(
                        game.game_pk, game.away.abbreviation, game.home.abbreviation
                    )
                    if performers:
                        lines = []
                        for h in performers["hitters"]:
                            lines.append(f"**{h['name']}** ({h['team']}) {h['summary']}")
                        for p in performers["pitchers"]:
                            lines.append(f"**{p['name']}** ({p['team']}) {p['summary']} (GS: {p['score']})")
                        if lines:
                            value += "\n\n**Top Performers**\n" + "\n".join(lines)

                embed = discord.Embed(title=game_title(game), description=value, color=discord.Color.blue())
                await interaction.followup.send(embed=embed)
                return

            title = f"MLB Scores ({parsed_date})" if parsed_date else "MLB Scores"
            if division:
                title += f" - {division.name}"
            if live:
                title += " - Live"
            current_embed = discord.Embed(title=title, color=discord.Color.blue())

            # For a specific team query (e.g. doubleheader), pre-fetch performers for all games
            performers_by_pk = {}
            if team_query:
                perf_results = await asyncio.gather(*(
                    self.bot.mlb_client.get_game_top_performers(
                        g.game_pk, g.away.abbreviation, g.home.abbreviation
                    )
                    for g in games if g.abstract_state != "Preview"
                ), return_exceptions=True)
                non_preview_games = [g for g in games if g.abstract_state != "Preview"]
                for g, result in zip(non_preview_games, perf_results):
                    if isinstance(result, dict):
                        performers_by_pk[g.game_pk] = result

            for game in games:
                name = game_name(game)
                value = f"```python\n{game.format_score_line()}\n```"
                if game.is_neutral_site():
                    value += f"\n📍 {game.venue_label()}"
                if team_query:
                    last_play = game.format_last_play()
                    if last_play:
                        value += f"\n{last_play}"

                perf = performers_by_pk.get(game.game_pk)
                if perf:
                    lines = []
                    for h in perf["hitters"]:
                        lines.append(f"**{h['name']}** ({h['team']}) {h['summary']}")
                    for p in perf["pitchers"]:
                        lines.append(f"**{p['name']}** ({p['team']}) {p['summary']} (GS: {p['score']})")
                    if lines:
                        value += "\n\n**Top Performers**\n" + "\n".join(lines)

                # Discord limits embeds to 25 fields and 6000 total characters
                if len(current_embed.fields) >= 25 or len(current_embed) + len(name) + len(value) > 5900:
                    embeds.append(current_embed)
                    current_embed = discord.Embed(title=f"{title} (Cont.)", color=discord.Color.blue())

                current_embed.add_field(name=name, value=value, inline=False)

            embeds.append(current_embed)
            await interaction.followup.send(embeds=embeds)
        else:
            if division and live:
                msg = f"No live {division.name} games right now."
            elif division:
                msg = f"No {division.name} games found."
            elif live:
                msg = "No live games right now."
            else:
                msg = "No games found."
            await interaction.followup.send(msg)

    @score.autocomplete('team')
    async def score_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @savant.command(name="pitches", description="Get a pitcher's pitch counts by inning, recent pitches, and pitch mix")
    @app_commands.describe(player="The pitcher to look up")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday, today)")
    async def pitches(self, interaction: discord.Interaction, player: str, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        resolved = await self.bot.mlb_client.resolve_player(player)
        if not resolved:
            await interaction.followup.send("Could not find that player.")
            return
        player_id = int(resolved['id'])

        # Find the player's current team so we can look up the right game
        session = await self.bot.mlb_client.get_session()
        async with session.get(f"{self.bot.mlb_client.BASE_URL}/people/{player_id}?hydrate=currentTeam") as resp:
            person = ((await resp.json()).get('people') or [{}])[0] if resp.status == 200 else {}
        team_id = person.get('currentTeam', {}).get('id')
        abbrevs = await self.bot.mlb_client.get_team_abbrevs()
        team = abbrevs.get(team_id, '')
        if not team:
            await interaction.followup.send("Could not determine this player's team.")
            return

        feed = await self.bot.mlb_client.get_pitcher_game_feed(team_query=team, date=parsed_date, player_id=player_id)

        if not feed or not feed.get('pitchers'):
            await interaction.followup.send("No pitcher data found for that team.")
            return

        inn_cols = feed['inning_columns']
        pitchers = feed['pitchers']

        # --- Section 1: pitch counts by inning ---
        name_w = max(len(p['name']) for p in pitchers)
        col_w = max(len(c) for c in inn_cols) if inn_cols else 1
        col_w = max(col_w, 2)
        header = f"{'PITCHER':<{name_w}}"
        for c in inn_cols:
            header += f" {c:>{col_w}}"
        header += f" {'TOTAL':>5}"
        rows = [header]
        for p in pitchers:
            row = f"{p['name']:<{name_w}}"
            for c in inn_cols:
                row += f" {p.get(c, ''):>{col_w}}"
            row += f" {p['total']:>5}"
            rows.append(row)
        inning_block = "\n".join(rows)

        embeds = []
        embed = discord.Embed(
            title=f"{feed['away']} @ {feed['home']} — Pitches",
            color=discord.Color.blue()
        )
        embed.description = f"```python\n{inning_block}\n```"

        # --- Section 2 & 3: per-pitcher last 5 pitches + pitch mix ---
        for p in pitchers:
            pitch_data = p.get('pitch_data', [])
            if not pitch_data:
                continue

            # Last 5 pitches
            last5 = pitch_data[-5:]
            last5_lines = [f"{'BATTER':<14} {'NUM':>3} {'INN':>3} {'DESCRIPTION':<15} {'PITCH':<11} {'VEL':>5}"]
            for pitch in last5:
                batter = (pitch.get('batter_name') or '')[:14]
                num = pitch.get('player_total_pitches', '')
                inn = pitch.get('inning', '')
                desc = (pitch.get('description') or '')[:15]
                pname = (pitch.get('pitch_name') or '')[:11]
                vel = pitch.get('start_speed', '')
                vel_str = f"{vel:.1f}" if isinstance(vel, (int, float)) else str(vel)
                last5_lines.append(f"{batter:<14} {str(num):>3} {str(inn):>3} {desc:<15} {pname: <11} {vel_str:>5}")
            last5_block = "\n".join(last5_lines)

            # Pitch mix summary from avg_pitch_speed on first entry
            mix_block = ""
            avg_speed_data = pitch_data[0].get('avg_pitch_speed', [])
            def _f(val, default=0.0):
                try:
                    return float(val)
                except (TypeError, ValueError):
                    return float(default)

            if avg_speed_data:
                mix_lines = [f"{'PITCH':<12} {'#':>3} {'SWSTR':>5} {'CALLED':>6} {'FOUL':>4} {'BIP':>3} {'AVG':>5} {'MIN':>5} {'MAX':>5}"]
                for entry in avg_speed_data:
                    ptype = entry.get('pitch_type', '')
                    if ptype == "4-Seam Fastball":
                        ptype = "4-Seam FB"
                    elif ptype == "2-Seam Fastball":
                        ptype = "2-Seam FB"
                    mix_lines.append(
                        f"{ptype:<12} "
                        f"{entry.get('count', 0):>3} "
                        f"{entry.get('swinging_strikes', 0):>5} "
                        f"{entry.get('called_strikes', 0):>6} "
                        f"{entry.get('fouls', 0):>4} "
                        f"{entry.get('balls_in_play', 0):>3} "
                        f"{_f(entry.get('avg_pitch_speed')):>5.1f} "
                        f"{_f(entry.get('min_pitch_speed')):>5.1f} "
                        f"{_f(entry.get('max_pitch_speed')):>5.1f}"
                    )
                # totals row
                total_pitches = sum(e.get('count', 0) for e in avg_speed_data)
                total_swstr = sum(e.get('swinging_strikes', 0) for e in avg_speed_data)
                total_called = sum(e.get('called_strikes', 0) for e in avg_speed_data)
                total_foul = sum(e.get('fouls', 0) for e in avg_speed_data)
                total_bip = sum(e.get('balls_in_play', 0) for e in avg_speed_data)
                all_speeds = [_f(e.get('avg_pitch_speed')) for e in avg_speed_data if e.get('avg_pitch_speed')]
                avg_all = sum(all_speeds) / len(all_speeds) if all_speeds else 0.0
                min_all = min((_f(e.get('min_pitch_speed')) for e in avg_speed_data if e.get('min_pitch_speed')), default=0.0)
                max_all = max((_f(e.get('max_pitch_speed')) for e in avg_speed_data if e.get('max_pitch_speed')), default=0.0)
                mix_lines.append(
                    f"{'ALL':<12} {total_pitches:>3} {total_swstr:>5} {total_called:>6} {total_foul:>4} {total_bip:>3} {avg_all:>5.1f} {min_all:>5.1f} {max_all:>5.1f}"
                )
                mix_block = "\n".join(mix_lines)

            field_val = f"```python\n{last5_block}\n```"
            if mix_block:
                field_val += f"```\n{mix_block}\n```"

            if len(embed) + len(p['name']) + len(field_val) > 5900:
                embeds.append(embed)
                embed = discord.Embed(color=discord.Color.blue())
            embed.add_field(name=p['name'], value=field_val, inline=False)

        embeds.append(embed)
        await interaction.followup.send(embeds=embeds)

    @pitches.autocomplete('player')
    async def pitches_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @savant.command(name="pitchchart", description="Plot every pitch a pitcher threw in a game on a strike zone, colored by pitch type")
    @app_commands.describe(player="The pitcher to look up", date="A specific date (e.g. 4/7/26, yesterday, today)")
    async def pitchchart(self, interaction: discord.Interaction, player: str, date: str = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)

        resolved = await self.bot.mlb_client.resolve_player(player)
        if not resolved:
            await interaction.followup.send("Could not find that player.")
            return
        player_id = int(resolved['id'])

        session = await self.bot.mlb_client.get_session()
        async with session.get(f"{self.bot.mlb_client.BASE_URL}/people/{player_id}?hydrate=currentTeam") as resp:
            person = ((await resp.json()).get('people') or [{}])[0] if resp.status == 200 else {}
        team_id = person.get('currentTeam', {}).get('id')
        abbrevs = await self.bot.mlb_client.get_team_abbrevs()
        team = abbrevs.get(team_id, '')
        if not team:
            await interaction.followup.send("Could not determine this player's team.")
            return

        feed = await self.bot.mlb_client.get_pitcher_game_feed(team_query=team, date=parsed_date, player_id=player_id)
        if not feed or not feed.get('pitchers'):
            await interaction.followup.send(f"No pitch data found for **{resolved['name']}** today.")
            return

        pitcher = feed['pitchers'][0]
        pitch_data = pitcher['pitch_data']
        matchup = f"{feed['away']} @ {feed['home']}"
        game_dt = datetime.strptime(parsed_date, "%Y-%m-%d") if parsed_date else et_now()
        game_date_full = game_dt.strftime("%b %d, %Y").replace(" 0", " ")

        loop = asyncio.get_event_loop()
        img_buffer = await loop.run_in_executor(None, generate_game_pitch_chart, pitch_data, pitcher['name'], matchup, game_date_full)

        safe_name = resolved['name'].replace(' ', '_').lower()
        filename = f"pitchchart_{safe_name}_{feed['away']}_{feed['home']}.png"

        embed = discord.Embed(
            title=f"{pitcher['name']} — Game Pitch Chart ({feed['away']} @ {feed['home']})",
            color=discord.Color.red()
        )
        embed.set_image(url=f"attachment://{filename}")
        await interaction.followup.send(embed=embed, file=discord.File(fp=img_buffer, filename=filename))

    @pitchchart.autocomplete('player')
    async def pitchchart_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)


    @mlb.command(name="box", description="Get the box score for a team's game today")
    @app_commands.describe(team="The team abbreviation or name (e.g. wsh, dodgers)")
    @app_commands.describe(date="A specific date (e.g. 4/7/26, yesterday). Leave blank for today.")
    @app_commands.describe(part="Which part of the box score to show")
    @app_commands.choices(part=[
        app_commands.Choice(name="All", value="all"),
        app_commands.Choice(name="Batting", value="batting"),
        app_commands.Choice(name="Pitching", value="pitching"),
        app_commands.Choice(name="Bench", value="bench"),
        app_commands.Choice(name="Notes and Info", value="notes_info"),
        app_commands.Choice(name="ABS Challenges", value="abs")
    ])
    async def box_score(self, interaction: discord.Interaction, team: str, date: str = None, part: app_commands.Choice[str] = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)
        show_part = part.value if part else "batting"
        result = await self._build_box_score(team, parsed_date, show_part)
        if isinstance(result, str):
            await interaction.followup.send(result)
            return
        embed, _ = result
        view = OptionView(
            {"batting": "Batting", "pitching": "Pitching", "bench": "Bench",
             "notes_info": "Notes & Info", "abs": "ABS", "all": "All"},
            show_part,
            lambda p: self._build_box_score(team, parsed_date, p),
        )
        view.message = await interaction.followup.send(embed=embed, view=view)

    async def _build_box_score(self, team: str, parsed_date: str, show_part: str):
        """Returns (embed, None) or an error string. Refetches each call so
        section switches during a live game show current numbers."""
        box = await self.bot.mlb_client.get_box_score(team_query=team, date=parsed_date)

        if not box:
            return "Could not find a game for that team/date."

        embed = discord.Embed(title=box.title, color=discord.Color.blue())

        desc = ""
        if show_part in ["all", "batting"]:
            desc += f"**{box.team_name} Batting**\n```python\n{box.format_batting()}\n```\n"

        if show_part in ["all", "pitching"]:
            desc += f"**{box.team_name} Pitching**\n```python\n{box.format_pitching()}\n```\n"

        if show_part in ["all", "bench"]:
            bench = box.format_bench()
            if bench:
                desc += f"**{box.team_name} Bench**\n```python\n{bench}\n```\n"
            elif show_part == "bench":
                desc += "No bench players available (everyone has entered the game)."

        if show_part == "abs":
            desc += box.format_abs_info()
            if not desc:
                desc = "No ABS Challenges found for this game."

        if show_part == "notes_info":
            desc += "No batting/pitching stats requested."

        if len(desc) > 4096:
            # If all are somehow too long for one embed description, split by block
            # This is extremely rare, but just in case
            embed.description = desc[:4093] + "..."
        else:
            embed.description = desc.strip()

        # Add notes and info as fields if they exist and fit, only if "all" or "notes_info" is selected
        if show_part in ["all", "notes_info"]:
            notes = ""
            if box.team_notes:
                notes += box.format_notes() + "\n"
            if box.game_info:
                notes += box.format_game_info()
            
            notes = notes.strip()
            if notes and len(embed) + len(notes) < 6000:
                if len(notes) > 1024:
                    notes = notes[:1021] + "..."
                embed.add_field(name="Notes & Info", value=notes, inline=False)
            elif not notes and show_part == "notes_info":
                embed.description = "No Notes or Game Info available."

        if box.game_date:
            embed.set_footer(text=box.game_date)

        return embed, None


    @mlb.command(name="bullpen", description="Get a team's bullpen availability and recent pitch counts")
    @app_commands.describe(team="The team abbreviation or name (e.g. wsh, dodgers)")
    async def bullpen(self, interaction: discord.Interaction, team: str):
        await interaction.response.defer()
        
        bullpen_data = await self.bot.mlb_client.get_bullpen(team_query=team)
        if not bullpen_data:
            await interaction.followup.send("Could not find bullpen data for that team. Make sure they have a game around today.")
            return

        embed = discord.Embed(title=f"{bullpen_data.team_name} Bullpen Availability", color=discord.Color.blue())
        embed.description = f"```\n{bullpen_data.format_table()}\n```"
        
        await interaction.followup.send(embed=embed)

    @bullpen.autocomplete('team')
    async def bullpen_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    async def stat_autocomplete(self, interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
        # Map common names to API internal stat keys
        stats_map = {
            "Home Runs (Hitting - HR)": "hitting|homeRuns",
            "Home Runs Allowed (Pitching - HR)": "pitching|homeRuns",
            "Batting Average (AVG)": "hitting|battingAverage",
            "Batting Average Against (BAA)": "pitching|battingAverage",
            "RBI": "hitting|runsBattedIn",
            "On Base Percentage (OBP)": "hitting|onBasePercentage",
            "OBP Against (Pitching)": "pitching|onBasePercentage",
            "Slugging Percentage (SLG)": "hitting|sluggingPercentage",
            "OPS": "hitting|onBasePlusSlugging",
            "OPS Against (Pitching)": "pitching|onBasePlusSlugging",
            "Hits (Hitting - H)": "hitting|hits",
            "Hits Allowed (Pitching - H)": "pitching|hits",
            "Runs (Hitting - R)": "hitting|runs",
            "Runs Allowed (Pitching - R)": "pitching|runs",
            "Stolen Bases (SB)": "hitting|stolenBases",
            "Walks (Hitting - BB)": "hitting|walks",
            "Walks (Pitching - BB)": "pitching|walks",
            "Strikeouts (Hitting - SO)": "hitting|strikeouts", 
            "Wins (W)": "pitching|wins",
            "ERA": "pitching|earnedRunAverage",
            "WHIP": "pitching|walksAndHitsPerInningPitched",
            "Saves (SV)": "pitching|saves",
            "Strikeouts (Pitching - SO)": "pitching|strikeouts",
            "Innings Pitched (IP)": "pitching|inningsPitched",
            "Games Played (Hitting - G)": "hitting|gamesPlayed",
            "Games Played (Pitching - G)": "pitching|gamesPlayed",
            "Doubles (2B)": "hitting|doubles",
            "Triples (3B)": "hitting|triples",
            "At Bats (AB)": "hitting|atBats",
            "Total Bases (TB)": "hitting|totalBases",
        }
        raw_stats = ['assists', 'shutouts', 'homeRuns', 'sacrificeBunts', 'sacrificeFlies', 'runs', 'groundoutToFlyoutRatio', 'stolenBases', 'battingAverage', 'groundOuts', 'numberOfPitches', 'onBasePercentage', 'caughtStealing', 'groundIntoDoublePlays', 'totalBases', 'earnedRunAverage', 'fieldingPercentage', 'walksAndHitsPerInningPitched', 'flyouts', 'hitByPitches', 'gamesPlayed', 'walks', 'sluggingPercentage', 'onBasePlusSlugging', 'runsBattedIn', 'triples', 'extraBaseHits', 'hits', 'atBats', 'strikeouts', 'doubles', 'totalPlateAppearances', 'intentionalWalks', 'wins', 'losses', 'saves', 'wildPitch', 'airOuts', 'balk', 'blownSaves', 'catcherEarnedRunAverage', 'catchersInterference', 'chances', 'completeGames', 'doublePlays', 'earnedRun', 'errors', 'gamesFinished', 'gamesStarted', 'hitBatsman', 'hitsPer9Inn', 'holds', 'innings', 'inningsPitched', 'outfieldAssists', 'passedBalls', 'pickoffs', 'pitchesPerInning', 'putOuts', 'rangeFactorPerGame', 'rangeFactorPer9Inn', 'saveOpportunities', 'stolenBasePercentage', 'strikeoutsPer9Inn', 'strikeoutWalkRatio', 'throwingErrors', 'totalBattersFaced', 'triplePlays', 'walksPer9Inn', 'winPercentage']

        choices = []
        for readable, stat_id in stats_map.items():
            if current.lower() in readable.lower() or current.lower() in stat_id.lower():
                choices.append(app_commands.Choice(name=readable, value=stat_id))
                
        existing_values = {c.value.split('|')[1] if '|' in c.value else c.value for c in choices}
        for rs in raw_stats:
            if current.lower() in rs.lower() and rs not in existing_values:
                choices.append(app_commands.Choice(name=rs, value=rs))
                
        return choices[:25]

    @mlb.command(name="leaders", description="View MLB player stat leaderboards")
    @app_commands.describe(stat="The statistic to view leaders for")
    @app_commands.describe(league="The league to filter by (AL/NL/All)")
    @app_commands.describe(year="The year to view leaders for (e.g. 2023). Defaults to current year.")
    @app_commands.choices(league=[
        app_commands.Choice(name="All", value="all"),
        app_commands.Choice(name="AL", value="al"),
        app_commands.Choice(name="NL", value="nl")
    ])
    @app_commands.describe(position="Position filter (e.g. C, 1B, 2B, SS, 3B, OF)")
    @app_commands.describe(player_pool="Player pool filter (Qualified, Rookies, All)")
    @app_commands.choices(player_pool=[
        app_commands.Choice(name="Qualified", value="QUALIFIED"),
        app_commands.Choice(name="All", value="ALL"),
        app_commands.Choice(name="Rookies (Qualified)", value="QUALIFIED_ROOKIES"),
        app_commands.Choice(name="Rookies (All)", value="ROOKIES")
    ])
    @app_commands.describe(stat_group="Filter by stat group (Hitting/Pitching/etc.)")
    @app_commands.choices(stat_group=[
        app_commands.Choice(name="Hitting", value="hitting"),
        app_commands.Choice(name="Pitching", value="pitching"),
        app_commands.Choice(name="Fielding", value="fielding"),
        app_commands.Choice(name="Catching", value="catching")
    ])
    @app_commands.describe(team="Filter by a specific team (e.g. wsh, dodgers)")
    @app_commands.describe(split="Optional situational split (e.g. vs Left, Home, RISP)")
    async def leaders(
        self,
        interaction: discord.Interaction,
        stat: str,
        stat_group: app_commands.Choice[str] = None,
        league: app_commands.Choice[str] = None,
        year: str = None,
        position: str = None,
        player_pool: app_commands.Choice[str] = None,
        team: str = None,
        reverse: bool = False,
        split: str = None,

    ):

        await interaction.response.defer()

        if split and split not in self._LEADER_SPLIT_NAMES:
            await interaction.followup.send("Unknown split — pick one from the autocomplete suggestions.")
            return

        team_id = None
        team_display = None
        if team:
            team_id = await self.bot.mlb_client.get_team_id(team)
            if not team_id:
                await interaction.followup.send("Could not find that team.")
                return
            team_display = team.upper() if len(team) <= 3 else team.capitalize()
        
        lg_val = league.value if league else None
        pool_val = player_pool.value if player_pool else None

        stat = STAT_ABBREVIATIONS.get(stat.lower(), stat)
        parts = stat.split("|")
        if len(parts) == 2:
            group_val = parts[0]
            stat_val = parts[1]
        else:
            default_pitching_stats = {"earnedRunAverage", "wins", "saves", "walksAndHitsPerInningPitched", "strikeoutsPer9Inn", "hitsPer9Inn", "walksPer9Inn", "homeRunsPer9", "strikeoutWalkRatio", "inningsPitched", "shutouts", "completeGames", "blownSaves", "holds", "balk", "wildPitch", "hitBatsman", "saveOpportunities", "runsScoredPer9"}
            group_val = stat_group.value if stat_group else ("pitching" if stat in default_pitching_stats else "hitting")
            stat_val = stat

        if pool_val is None and stat_val in COUNTING_STATS:
            pool_val = "ALL"

        leaders_list = await self.bot.mlb_client.get_leaders(stat=stat_val, stat_group=group_val, league=lg_val, position=position, player_pool=pool_val, team_id=team_id, year=year, reverse=reverse, split=split)


        if not leaders_list:
            await interaction.followup.send("Could not find any leaders for those filters.")
            return
            
        desc = "```python\n"
        desc += f"{Leader.header(stat_group=group_val, stat_label=STAT_ABBR_DISPLAY.get(stat_val, stat_val.upper()))}\n"
        for leader in leaders_list:
            desc += f"{leader.format()}\n"
        desc += "```"

        title_parts = []
        if year: title_parts.append(year)
        if team_display: title_parts.append(team_display)

        if pool_val == "ROOKIES": title_parts.append("Rookie")
        if lg_val and lg_val != "all": title_parts.append(lg_val.upper())
        if position: title_parts.append(position.upper())
        if split: title_parts.append(self._LEADER_SPLIT_NAMES.get(split, split))
        
        display_stat = stat_val.capitalize()
        stats_map_display = {
            "Home Runs": "homeRuns", "Batting Average": "battingAverage", "RBI": "runsBattedIn",
            "OBP": "onBasePercentage", "SLG": "sluggingPercentage", "OPS": "onBasePlusSlugging",
            "Hits": "hits", "Runs": "runs", "Stolen Bases": "stolenBases", "Walks": "walks",
            "Strikeouts": "strikeouts", "Wins": "wins", "ERA": "earnedRunAverage", 
            "WHIP": "walksAndHitsPerInningPitched", "Saves": "saves", "Innings Pitched": "inningsPitched",
            "Games Played": "gamesPlayed", "Doubles": "doubles", "Triples": "triples", 
            "At Bats": "atBats", "Total Bases": "totalBases"
        }
        for readable, stat_id in stats_map_display.items():
            if stat_id == stat_val:
                display_stat = readable
                break

        if display_stat in ["Strikeouts", "Walks", "Home Runs", "Hits", "Runs", "Games Played", "Doubles", "Triples", "Batting Average", "OBP", "OPS"]:
            if group_val == 'pitching' and display_stat in ["Home Runs", "Hits", "Runs", "Doubles", "Triples"]:
                display_stat = f"{display_stat} Allowed"
            elif group_val == 'pitching' and display_stat == "Batting Average":
                display_stat = "Batting Average Against (BAA)"
            elif group_val == 'pitching' and display_stat in ["OBP", "OPS"]:
                display_stat = f"{display_stat} Against"
            else:
                display_stat = f"{display_stat} ({group_val.capitalize()})"
                
        title_parts.append(display_stat + " Leaders")
        title_str = " ".join(title_parts)

        embed = discord.Embed(title=title_str, description=desc, color=discord.Color.blue())
        await interaction.followup.send(embed=embed)


    @leaders.autocomplete('stat')
    async def leaders_stat_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.stat_autocomplete(interaction, current)

    @leaders.autocomplete('team')
    async def leaders_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    _POSITION_OPTIONS = [
        ("C", "Catcher"), ("1B", "First Base"), ("2B", "Second Base"), ("3B", "Third Base"),
        ("SS", "Shortstop"), ("OF", "Outfield (LF/CF/RF)"), ("LF", "Left Field"),
        ("CF", "Center Field"), ("RF", "Right Field"), ("DH", "Designated Hitter"), ("P", "Pitcher"),
    ]

    async def position_autocomplete(self, interaction: discord.Interaction, current: str):
        cur = current.lower()
        matches = [
            app_commands.Choice(name=f"{name} ({value})", value=value)
            for value, name in self._POSITION_OPTIONS
            if cur in name.lower() or cur in value.lower()
        ]
        return matches[:25]

    @leaders.autocomplete('position')
    async def leaders_position_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.position_autocomplete(interaction, current)

    # Single (non-grouped) situational splits only — a leaderboard sorts on one
    # split at a time, unlike /mlb splits which can show grouped pairs per player.
    _LEADER_SPLIT_OPTIONS = [
        (v, n) for v, n in _SPLIT_OPTIONS if not v.startswith("grp_") and not v.startswith("all_")
    ]
    _LEADER_SPLIT_NAMES = {v: n for v, n in _LEADER_SPLIT_OPTIONS}

    @leaders.autocomplete('split')
    async def leaders_split_autocomplete(self, interaction: discord.Interaction, current: str):
        cur = current.lower()
        matches = [
            app_commands.Choice(name=name, value=value)
            for value, name in self._LEADER_SPLIT_OPTIONS
            if cur in name.lower() or cur in value.lower()
        ]
        return matches[:25]


    @mlb.command(name="team_leaders", description="View MLB team stat leaderboards")
    @app_commands.describe(stat="The statistic to view leaders for")
    @app_commands.describe(league="The league to filter by (AL/NL/All)")
    @app_commands.describe(year="The year to view leaders for (e.g. 2023). Defaults to current year.")


    @app_commands.choices(league=[
        app_commands.Choice(name="All", value="all"),
        app_commands.Choice(name="AL", value="103"),
        app_commands.Choice(name="NL", value="104")
    ])
    @app_commands.describe(split="Optional situational split (e.g. vs Left, Home, RISP)")
    @app_commands.describe(position="Position filter (e.g. C, 1B, 2B, SS, 3B, OF) — ranks teams by that position group's combined stats")
    async def team_leaders(
        self,
        interaction: discord.Interaction,
        stat: str,
        league: app_commands.Choice[str] = None,
        year: str = None,
        reverse: bool = False,
        split: str = None,
        position: str = None,

    ):

        await interaction.response.defer()

        if split and split not in self._LEADER_SPLIT_NAMES:
            await interaction.followup.send("Unknown split — pick one from the autocomplete suggestions.")
            return

        lg_val = league.value if league else None

        stat = STAT_ABBREVIATIONS.get(stat.lower(), stat)
        parts = stat.split("|")
        if len(parts) == 2:
            group_val = parts[0]
            stat_val = parts[1]
        else:
            default_pitching_stats = {"earnedRunAverage", "wins", "saves", "walksAndHitsPerInningPitched", "strikeoutsPer9Inn", "hitsPer9Inn", "walksPer9Inn", "homeRunsPer9", "strikeoutWalkRatio", "inningsPitched", "shutouts", "completeGames", "blownSaves", "holds", "balk", "wildPitch", "hitBatsman", "saveOpportunities", "runsScoredPer9"}
            group_val = "pitching" if stat in default_pitching_stats else "hitting"
            stat_val = stat

        leaders_list = await self.bot.mlb_client.get_team_leaders(stat=stat_val, stat_group=group_val, league=lg_val, year=year, reverse=reverse, split=split, position=position)



        if not leaders_list:
            await interaction.followup.send("Could not find any team leaders for those filters.")
            return
            
        desc = "```python\n"
        for leader in leaders_list:
            desc += f"{leader.format(is_team=True)}\n"
        desc += "```"

        title_parts = []
        if year: title_parts.append(year)
        if lg_val:
            title_parts.append("AL" if lg_val == "103" else "NL")
        if split: title_parts.append(self._LEADER_SPLIT_NAMES.get(split, split))
        if position: title_parts.append(position.upper())


        display_stat = stat_val.capitalize()
        stats_map_display = {
            "Home Runs": "homeRuns", "Batting Average": "battingAverage", "RBI": "runsBattedIn",
            "OBP": "onBasePercentage", "SLG": "sluggingPercentage", "OPS": "onBasePlusSlugging",
            "Hits": "hits", "Runs": "runs", "Stolen Bases": "stolenBases", "Walks": "walks",
            "Strikeouts": "strikeouts", "Wins": "wins", "ERA": "earnedRunAverage",
            "WHIP": "walksAndHitsPerInningPitched", "Saves": "saves", "Innings Pitched": "inningsPitched",
            "Games Played": "gamesPlayed", "Doubles": "doubles", "Triples": "triples",
            "At Bats": "atBats", "Total Bases": "totalBases"
        }
        for readable, stat_id in stats_map_display.items():
            if stat_id == stat_val:
                display_stat = readable
                break

        if display_stat in ["Strikeouts", "Walks", "Home Runs", "Hits", "Runs", "Games Played", "Doubles", "Triples", "Batting Average", "OBP", "OPS"]:
            if group_val == 'pitching' and display_stat in ["Home Runs", "Hits", "Runs", "Doubles", "Triples"]:
                display_stat = f"{display_stat} Allowed"
            elif group_val == 'pitching' and display_stat == "Batting Average":
                display_stat = "Batting Average Against (BAA)"
            elif group_val == 'pitching' and display_stat in ["OBP", "OPS"]:
                display_stat = f"{display_stat} Against"
            else:
                display_stat = f"{display_stat} ({group_val.capitalize()})"

        title_parts.append(display_stat + " Team Leaders")
        title_str = " ".join(title_parts)

        embed = discord.Embed(title=title_str, description=desc, color=discord.Color.blue())
        await interaction.followup.send(embed=embed)

    @team_leaders.autocomplete('stat')
    async def team_leaders_stat_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.stat_autocomplete(interaction, current)

    @team_leaders.autocomplete('split')
    async def team_leaders_split_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.leaders_split_autocomplete(interaction, current)

    @team_leaders.autocomplete('position')
    async def team_leaders_position_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.position_autocomplete(interaction, current)



    @savant.command(name="zoneplot", description="Show a batter's hitting zone heatmap from Baseball Savant")
    @app_commands.describe(player="Batter name", year="Season year (default: current)", chart_type="Stat to display (default: ba)")
    @app_commands.choices(chart_type=[
        app_commands.Choice(name="Batting Average (BA)", value="ba"),
        # app_commands.Choice(name="Slugging (SLG)", value="slg"),
        # app_commands.Choice(name="wOBA", value="woba"),
        # app_commands.Choice(name="xBA", value="xba"),
        # app_commands.Choice(name="xSLG", value="xslg"),
        # app_commands.Choice(name="xwOBA", value="xwoba"),
        app_commands.Choice(name="Whiff %", value="whiff_percent"),
        app_commands.Choice(name="Swing %", value="swing_percent"),
    ])
    async def zoneplot_command(self, interaction: discord.Interaction, player: str, year: str = None, chart_type: str = "ba"):
        await interaction.response.defer()
        data = await self.bot.mlb_client.get_zone_plot_data(player, year=year, chart_type=chart_type)
        if not data:
            await interaction.followup.send(f"No zone data found for **{player}**.")
            return

        loop = asyncio.get_event_loop()
        img_buffer = await loop.run_in_executor(None, generate_zone_plot, data)

        label_map = {
            'ba': 'BA', 'slg': 'SLG', 'obp': 'OBP', 'woba': 'wOBA',
            'xba': 'xBA', 'xslg': 'xSLG', 'xwoba': 'xwOBA',
            'whiff_percent': 'Whiff%', 'swing_percent': 'Swing%',
        }
        chart_label = label_map.get(chart_type, chart_type.upper())
        safe_name = data['player_name'].replace(' ', '_').lower()
        filename = f"zoneplot_{safe_name}_{data['year']}_{chart_type}.png"

        embed = discord.Embed(
            title=f"{data['player_name']} — {chart_label} Zone Plot ({data['year']})",
            color=discord.Color.red()
        )
        embed.set_image(url=f"attachment://{filename}")
        await interaction.followup.send(embed=embed, file=discord.File(fp=img_buffer, filename=filename))

    @zoneplot_command.autocomplete('player')
    async def zoneplot_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @savant.command(name="spraychart", description="Show a batter's batted-ball spray chart from Baseball Savant")
    @app_commands.describe(
        player="Batter name",
        year="Season year (default: current season), or 'career' for all seasons",
        stadium="Draw the field as this team's ballpark (default: the batter's current home park)",
    )
    async def spraychart_command(self, interaction: discord.Interaction, player: str, year: str = None, stadium: str = None):
        await interaction.response.defer()
        field_info = None
        if stadium:
            field_info = await self.bot.mlb_client.get_team_field_info(stadium)
            if not field_info:
                await interaction.followup.send(f"Couldn't find a ballpark for **{stadium}**.")
                return
        data = await self.bot.mlb_client.get_spray_chart_data(player, year=year, field_info=field_info)
        if not data:
            msg = f"No spray data found for **{player}**"
            msg += f" in {year}." if year and year.strip().lower() != 'career' else "."
            await interaction.followup.send(msg)
            return

        loop = asyncio.get_event_loop()
        img_buffer = await loop.run_in_executor(None, generate_spray_chart, data)

        safe_name = data['player_name'].replace(' ', '_').lower()
        safe_year = str(data['year']).replace(' ', '_').lower()
        filename = f"spraychart_{safe_name}_{safe_year}.png"

        embed = discord.Embed(
            title=f"{data['player_name']} — Spray Chart ({data['year']})",
            color=discord.Color.red()
        )
        embed.set_image(url=f"attachment://{filename}")
        await interaction.followup.send(embed=embed, file=discord.File(fp=img_buffer, filename=filename))

    @spraychart_command.autocomplete('player')
    async def spraychart_player_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.player_autocomplete(interaction, current)

    @spraychart_command.autocomplete('stadium')
    async def spraychart_stadium_autocomplete(self, interaction: discord.Interaction, current: str):
        choices = await self.team_autocomplete(interaction, current)
        return [c for c in choices if c.value != 'all']

    @mlb.command(name="homeruns", description="Get home runs across the league today")
    @app_commands.describe(
        date="A specific date (e.g. 4/7/26, yesterday, +2, -5)",
        count="Number of home runs to show (default 10, max 25)",
        sort="How to sort the results (default: most recent)"
    )
    @app_commands.choices(sort=[
        app_commands.Choice(name="Most Recent", value="recent"),
        app_commands.Choice(name="Most (HR #)", value="most"),
        app_commands.Choice(name="Longest Distance", value="long"),
        app_commands.Choice(name="Shortest Distance", value="short"),
        app_commands.Choice(name="Fastest EV", value="fast"),
        app_commands.Choice(name="Slowest EV", value="slow"),
        app_commands.Choice(name="Highest Launch Angle", value="high"),
        app_commands.Choice(name="Lowest Launch Angle", value="low"),
    ])
    async def homeruns(self, interaction: discord.Interaction, date: str = None, count: int = 10, sort: app_commands.Choice[str] = None):
        await interaction.response.defer()
        parsed_date = parse_date(date)
        count = min(max(count, 1), 25)
        sort_val = sort.value if sort else "recent"

        all_hrs = await self.bot.mlb_client.get_recent_home_runs(date=parsed_date)

        if not all_hrs:
            await interaction.followup.send("No home runs found for that date.")
            return

        sort_configs = {
            "recent": (lambda h: h['time'],        True,  False),
            "most":   (lambda h: h['num'],          True,  False),
            "long":   (lambda h: h['dist'],         True,  True),
            "short":  (lambda h: h['dist'],         False, True),
            "fast":   (lambda h: h['ev'],           True,  True),
            "slow":   (lambda h: h['ev'],           False, True),
            "high":   (lambda h: h['la'],           True,  True),
            "low":    (lambda h: h['la'],           False, True),
        }
        key_fn, reverse, needs_value = sort_configs[sort_val]
        if needs_value:
            hrs = sorted((h for h in all_hrs if key_fn(h)), key=key_fn, reverse=reverse)[:count]
        else:
            hrs = sorted(all_hrs, key=key_fn, reverse=reverse)[:count]

        sort_labels = {
            "recent": "Most recent home runs (most recent on top)",
            "most":   "Home runs by HR # (highest on top)",
            "long":   "Home runs by distance (longest on top)",
            "short":  "Home runs by distance (shortest on top)",
            "fast":   "Home runs by exit velocity (fastest on top)",
            "slow":   "Home runs by exit velocity (slowest on top)",
            "high":   "Home runs by launch angle (highest on top)",
            "low":    "Home runs by launch angle (lowest on top)",
        }
        header_line = sort_labels[sort_val] + ":\n\n"

        if sort_val == "recent":
            first = hrs[0]
            try:
                t = datetime.strptime(first['time'], "%Y-%m-%dT%H:%M:%S.%fZ")
                from datetime import timezone
                mins_ago = int((datetime.now(timezone.utc).replace(tzinfo=None) - t).total_seconds() / 60)
                recency = f"{mins_ago} minute{'s' if mins_ago != 1 else ''} ago" if mins_ago < 60 else f"{mins_ago // 60} hour{'s' if mins_ago // 60 != 1 else ''} ago"
                header_line += f"({first['batter_team']} {first['batter']}'s homer: {recency})\n"
            except Exception:
                pass

        def abbrev_name(full_name: str) -> str:
            parts = full_name.split()
            if len(parts) >= 2:
                return f"{parts[0][0]}.{' '.join(parts[1:])}"
            return full_name

        header_row = (
            f"{'NUM':>3} {'TM':3} {'BATTER':<13} {'TM':3} {'PITCHER':<13} "
            f"{'R':>1} {'DIST':>4} {'EV':>5} {'LA':>3}"
        )
        sep = "-" * len(header_row)
        rows = [header_row, sep]
        for h in hrs:
            ev_str = f"{h['ev']:.1f}" if h['ev'] else "   -"
            dist_str = str(h['dist']) if h['dist'] else "  -"
            la_str = str(h['la']) if h['la'] else " -"
            num_str = str(h['num']) if h['num'] else " -"
            rows.append(
                f"{num_str:>3} {h['batter_team']:3} {abbrev_name(h['batter'])[:13]:<13} "
                f"{h['pitcher_team']:3} {abbrev_name(h['pitcher'])[:13]:<13} "
                f"{h['rbi']:>1} {dist_str:>4} {ev_str:>5} {la_str:>3}"
            )

        table = "\n".join(rows)
        embed = discord.Embed(
            title=f"Home Runs — {parsed_date or 'Today'}",
            description=f"{header_line}```python\n{table}\n```",
            color=discord.Color.red()
        )
        view = HomeRunView(hrs[:25])
        view.message = await interaction.followup.send(embed=embed, view=view)

    @mlb.command(name="next", description="Get the upcoming games for a team")
    @app_commands.describe(team="The team abbreviation or name (e.g. wsh, dodgers)")
    @app_commands.describe(games="Number of games to show (default 3, max 10)")
    async def next_games(self, interaction: discord.Interaction, team: str, games: int = 3):
        await self._send_schedule(interaction, team, games, past=False)

    @next_games.autocomplete('team')
    async def next_games_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    @mlb.command(name="past", description="Get the recently completed games for a team")
    @app_commands.describe(team="The team abbreviation or name (e.g. wsh, dodgers)")
    @app_commands.describe(games="Number of games to show (default 3, max 10)")
    async def past_games(self, interaction: discord.Interaction, team: str, games: int = 3):
        await self._send_schedule(interaction, team, games, past=True)

    @past_games.autocomplete('team')
    async def past_games_team_autocomplete(self, interaction: discord.Interaction, current: str):
        return await self.team_autocomplete(interaction, current)

    async def _send_schedule(self, interaction: discord.Interaction, team: str, num_games: int, past: bool):
        await interaction.response.defer()
        num_games = max(1, min(10, num_games))

        games = await self.bot.mlb_client.get_team_schedule(team, num_games=num_games, past=past)

        if not games:
            await interaction.followup.send(f"Could not find any {'past' if past else 'upcoming'} games for that team.")
            return

        direction = "Past" if past else "Next"
        
        target_abbr = team.upper()
        query = team.lower()
        aliases = {"nats": "nationals", "yanks": "yankees", "cards": "cardinals", "dbacks": "diamondbacks", "barves": "braves"}
        query = aliases.get(query, query)
        # Check abbreviation matches first so short queries like "lad" don't get
        # substring-matched into an opponent's name (e.g. "lad" inside "Philadelphia").
        for g in games:
            if query == g.away.abbreviation.lower():
                target_abbr = g.away.abbreviation
                break
            elif query == g.home.abbreviation.lower():
                target_abbr = g.home.abbreviation
                break
        else:
            for g in games:
                if query in g.away.name.lower():
                    target_abbr = g.away.abbreviation
                    break
                elif query in g.home.name.lower():
                    target_abbr = g.home.abbreviation
                    break

        embeds = []
        title = f"{direction} {len(games)} Games for {target_abbr}"
        current_embed = discord.Embed(title=title, color=discord.Color.blue())
        
        for game in games:
            date_str = game.game_date_str or "Unknown Date"
            if game.abstract_state == "Live":
                name = f"🔴 {game.away.abbreviation} @ {game.home.abbreviation} - {game.status} ({date_str})"
            elif game.abstract_state == "Final":
                final_str = f"{game.status}/{game.inning}" if game.inning != 9 and game.inning > 0 else game.status
                name = f"🏁 {game.away.abbreviation} @ {game.home.abbreviation} - {final_str} ({date_str})"
            else:
                name = f"🗓️ {game.away.abbreviation} @ {game.home.abbreviation} - {game.status} ({date_str})"

            value = f"```python\n{game.format_score_line()}\n```"
            
            if len(current_embed.fields) >= 25 or len(current_embed) + len(name) + len(value) > 5900:
                embeds.append(current_embed)
                current_embed = discord.Embed(title=f"{title} (Cont.)", color=discord.Color.blue())
                
            current_embed.add_field(name=name, value=value, inline=False)
            
        embeds.append(current_embed)
        await interaction.followup.send(embeds=embeds)

async def setup(bot):
    await bot.add_cog(MLBSlash(bot))
