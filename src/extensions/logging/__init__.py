from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import discord

from core import Cog

from .avatars import Avatars
from .commands import Commands
from .guild import Guild
from .users import User
from .voice import VoiceHistory

if TYPE_CHECKING:
    from core import Fishie


class Logging(Avatars, Guild, User, Commands, VoiceHistory):
    """Track and view your profile history"""

    emoji = discord.PartialEmoji(name="\U0001fab5")

    def __init__(self, bot: Fishie):
        super().__init__()
        self.bot = bot
        self._voice_lock = asyncio.Lock()


async def setup(bot: Fishie):
    await bot.add_cog(Logging(bot))
