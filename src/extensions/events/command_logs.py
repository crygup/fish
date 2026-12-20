from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from core import SILENT_COMMAND_USERS, Cog, is_operational_guild
from core.badges import schedule_stat_badge_refresh
from core.handoff import is_legacy_instance

if TYPE_CHECKING:
    from context import Context


class CommandLogs(Cog):
    def _can_log(self, user_id: int, guild_id: int | None, command: str) -> bool:
        cache = self.bot.db_cache
        return (
            user_id not in SILENT_COMMAND_USERS.get(command, frozenset())
            and cache.guild_tracking_enabled(guild_id, "commands")
            and not cache.user_tracking_opted_out(user_id, "commands")
        )

    async def _record_command(
        self,
        *,
        user_id: int,
        guild_id: int | None,
        channel_id: int | None,
        message_id: int | None,
        command_name: str,
    ) -> None:
        if not self._can_log(user_id, guild_id, command_name):
            return
        await self.bot.pool.execute(
            """
            INSERT INTO command_logs(
                user_id, guild_id, channel_id, message_id, command, created_at
            ) VALUES ($1, $2, $3, $4, $5, $6)
            """,
            user_id,
            guild_id,
            channel_id,
            message_id,
            command_name,
            discord.utils.utcnow(),
        )
        schedule_stat_badge_refresh(self.bot)

    @commands.Cog.listener("on_command")
    async def on_command(self, ctx: Context):
        if ctx.command is None:
            return
        # The legacy application only presents the replacement notice during
        # the migration window.  Do not count those attempts as real command
        # usage or let them influence command badges/statuses.
        if is_legacy_instance(self.bot):
            return
        if is_operational_guild(ctx.guild):
            return
        if not self._can_log(
            ctx.author.id, ctx.guild.id if ctx.guild else None, ctx.command.qualified_name.casefold()
        ):
            return

        ctx.bot.logger.info(
            "Command %s invoked by user_id=%s guild_id=%s channel_id=%s",
            ctx.command.qualified_name,
            ctx.author.id,
            ctx.guild.id if ctx.guild else None,
            getattr(ctx.channel, "id", None),
        )

    @commands.Cog.listener("on_command_completion")
    async def on_command_completion(self, ctx: Context):
        # Hybrid slash invocations also emit app_command_completion.
        if ctx.command is None or ctx.interaction is not None:
            return
        if is_legacy_instance(self.bot):
            return
        if is_operational_guild(ctx.guild):
            return
        message = getattr(ctx, "message", None)
        channel = getattr(ctx, "channel", None)
        await self._record_command(
            user_id=ctx.author.id,
            guild_id=ctx.guild.id if ctx.guild else None,
            channel_id=getattr(channel, "id", None),
            message_id=getattr(message, "id", None),
            # ``name`` only contains the leaf (for example ``py``).  The
            # qualified name keeps every group level, including nested groups.
            command_name=ctx.command.qualified_name.casefold(),
        )

    @commands.Cog.listener("on_app_command_completion")
    async def on_app_command_completion(self, interaction, command) -> None:
        """Record successful application commands under their text command names."""

        # Context menus also dispatch completion after handled rejections.
        if interaction.command_failed or is_legacy_instance(self.bot):
            return
        if is_operational_guild(interaction.guild_id):
            return
        source = getattr(command, "wrapped", command)
        qualified_name = source.qualified_name.casefold()
        if qualified_name == "identify song":
            qualified_name = "shazam"
        await self._record_command(
            user_id=interaction.user.id,
            guild_id=interaction.guild_id,
            channel_id=interaction.channel_id,
            # Interactions do not have a message in DMs, but the interaction
            # ID still gives this log row a stable source identifier.
            message_id=interaction.id,
            command_name=qualified_name,
        )
