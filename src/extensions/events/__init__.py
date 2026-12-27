from __future__ import annotations

import asyncio
import random
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from core import is_operational_guild
from services.history.messages import save_messages

from .auto_download import AutoDownload
from .auto_reactions import Reactions
from .auto_upload import AutoUpload
from .boards import BoardEvents
from .command_error import CommandErrors
from .command_logs import CommandLogs
from .corn import (
    CORN_EMOJI,
    CORN_REACTION_USER_IDS,
    SPECIAL_REACTION_GROUPS,
    CornReacts,
    is_special_reaction_target,
)
from .guilds import Guilds
from .pokemon import Pokemon
from .reactions import ReactionLogs
from .statuses import StatusCog
from .tasks import Tasks
from .xp import XPCog

if TYPE_CHECKING:
    from core import Fishie


class Events(
    CommandErrors,
    CommandLogs,
    Tasks,
    AutoDownload,
    AutoUpload,
    Pokemon,
    Reactions,
    Guilds,
    XPCog,
    StatusCog,
    BoardEvents,
    CornReacts,
    ReactionLogs,
):
    emoji = discord.PartialEmoji(name="\U0001f3a7")
    hidden: bool = True

    def __init__(self, bot: Fishie):
        super().__init__()
        self.bot = bot
        self._presence_lock = asyncio.Lock()
        self._presence_cache = {}
        self.cd_mapping = commands.CooldownMapping.from_cooldown(
            1, 5, commands.BucketType.member
        )
        self.xp_cd = commands.CooldownMapping.from_cooldown(
            1, 60, commands.BucketType.user
        )

    async def cog_load(self) -> None:
        # ``Tasks.cog_load`` starts the durable notification/cleanup loops.
        # Guild capacity is owned by ``Guilds`` but this class is a single
        # mixed-in cog, so start its loop here after the parent hooks finish.
        await super().cog_load()
        if self.bot.is_legacy_bot:
            return
        self.presence_heartbeat.start()
        if not self.capacity_check_task.is_running():
            self.capacity_check_task.start()

    async def cog_unload(self) -> None:
        self.presence_heartbeat.cancel()
        self.capacity_check_task.cancel()
        await super().cog_unload()

    @commands.Cog.listener("on_message")
    async def on_tracked_message(self, message: discord.Message) -> None:
        if message.guild is not None:
            await save_messages(self.bot, message.guild.id, [message])

    @commands.Cog.listener("on_raw_message_edit")
    async def on_tracked_message_edit(self, event: discord.RawMessageUpdateEvent) -> None:
        # Ignore partial updates such as Discord adding an embed preview.
        if "author" in event.data and "content" in event.data and event.message.edited_at:
            await self.on_tracked_message(event.message)

    @commands.Cog.listener("on_raw_message_delete")
    @commands.Cog.listener("on_raw_bulk_message_delete")
    async def on_tracked_messages_deleted(
        self, event: discord.RawMessageDeleteEvent | discord.RawBulkMessageDeleteEvent
    ) -> None:
        # Exclude observed deletions from word clouds without erasing the log.
        if (
            not event.guild_id
            or self.bot.is_legacy_bot
            or is_operational_guild(event)
        ):
            return
        ids = (
            event.message_ids
            if isinstance(event, discord.RawBulkMessageDeleteEvent)
            else [event.message_id]
        )
        await self.bot.pool.execute(
            """UPDATE tracked_messages SET details=details || '{"deleted":true}'::jsonb
               WHERE guild_id=$1 AND channel_id=$2 AND message_id=ANY($3::bigint[])
                 AND NOT (details ? 'deleted')""",
            event.guild_id,
            event.channel_id,
            list(ids),
        )

    def _can_react(self, message: discord.Message) -> bool:
        if self.bot.is_legacy_bot or is_operational_guild(message):
            return False
        if self.bot.user is not None and message.author.id == self.bot.user.id:
            return False
        guild_id = message.guild.id if message.guild is not None else None
        return is_special_reaction_target(message.author.id, guild_id)

    @staticmethod
    async def _react_group(message: discord.Message, emojis: tuple[str, ...]) -> None:
        try:
            for emoji in emojis:
                await message.add_reaction(emoji)
        except (discord.HTTPException, TypeError, ValueError):
            # Skip the rest of the group if the message or permissions disappear.
            return

    @commands.Cog.listener("on_message")
    async def on_corn_message(self, message: discord.Message) -> None:
        if self._can_react(message) and random.randrange(800) == 0:
            await self._react_group(message, (CORN_EMOJI,))

    @commands.Cog.listener("on_message")
    async def on_special_reaction_message(self, message: discord.Message) -> None:
        if self._can_react(message) and random.randrange(1000) == 0:
            await self._react_group(message, random.choice(SPECIAL_REACTION_GROUPS))


async def setup(bot: Fishie):
    await bot.add_cog(Events(bot))
