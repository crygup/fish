from __future__ import annotations

from typing import TYPE_CHECKING

import discord

from . import slash
from .commands import Images, describe_text_numeric_ranges

if TYPE_CHECKING:
    from core import Fishie


class MediaEffects(Images, name="Media Effects"):
    """Edit images, GIFs, videos and audio.

    For `media`, attach a file, reply to one or use a member, emoji or link.
    """

    emoji = discord.PartialEmoji(name="\U0001f5bc\ufe0f")
    aliases = ["media", "effects"]

    def __init__(self, bot: Fishie) -> None:
        self.bot = bot
        for command in self.walk_commands():
            describe_text_numeric_ranges(command)
        self.__cog_app_commands__.extend(
            slash.build_groups(self, slash.MENUS, slash.GROUP_DESCRIPTIONS)
        )
        paths = {c.qualified_name: c for c in self.walk_commands()}
        for name, metadata in slash.slash_paths(self.__cog_app_commands__).items():
            paths[name].extras.update(metadata)


async def setup(bot: Fishie) -> None:
    await bot.add_cog(MediaEffects(bot))
