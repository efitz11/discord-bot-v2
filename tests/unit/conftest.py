import os
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

import cogs.cfb
import cogs.monitor
import cogs.quiz
from cogs.mlb import MLBSlash

STATEFUL_MODULES = (cogs.cfb, cogs.monitor, cogs.quiz)


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Point every cog's *_FILE state path at tmp_path so tests never read or write
    the real state files in the repo dir (STATE_DIR defaults to ".")."""
    for mod in STATEFUL_MODULES:
        for name, value in vars(mod).items():
            if name.endswith("_FILE") and isinstance(value, str):
                monkeypatch.setattr(mod, name, str(tmp_path / os.path.basename(value)))


@pytest.fixture
def mock_bot():
    bot = MagicMock()
    bot.mlb_client = AsyncMock()
    bot.favorite_team = "WSH"
    bot.favorite_team_name = "nationals"
    return bot


@pytest.fixture
def cog(mock_bot):
    """MLBSlash cog. Test modules for other cogs override this fixture."""
    return MLBSlash(bot=mock_bot)


@pytest.fixture
def interaction():
    inter = MagicMock(spec=discord.Interaction)
    inter.response = AsyncMock()
    inter.followup = AsyncMock()
    return inter
