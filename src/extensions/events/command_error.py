from __future__ import annotations

import datetime
import secrets
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from core import Cog, is_operational_guild
from utils.views import notice_kwargs

if TYPE_CHECKING:
    from context import Context


class CommandErrors(Cog):
    @staticmethod
    def _cooldown_message(retry_after: float) -> str:
        """Render cooldown expiry as Discord's relative timestamp."""

        expires_at = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(
            seconds=max(0.0, float(retry_after))
        )
        return f"Try again {discord.utils.format_dt(expires_at, 'R')}."

    @commands.Cog.listener("on_command_error")
    async def on_command_error(self, ctx: Context, error: commands.CommandError):
        cog = ctx.cog
        command = ctx.command

        if command is None:
            return

        if ctx.author.id in command.extras.get("silent_users", ()):
            return

        if hasattr(ctx.command, "on_error"):
            return

        if cog and cog._get_overridden_method(cog.cog_command_error) is not None:
            return

        if isinstance(error, commands.NotOwner):
            return

        expected = isinstance(
            error,
            (
                commands.UserInputError,
                commands.CheckFailure,
                commands.CommandOnCooldown,
                commands.DisabledCommand,
                commands.MaxConcurrencyReached,
            ),
        )
        if not expected:
            error_id = secrets.token_hex(4)
            ctx.bot.logger.error(
                "Command %s failed (reference %s)",
                command.qualified_name,
                error_id,
                exc_info=(type(error), error, error.__traceback__),
            )

        try:
            if isinstance(error, commands.CommandOnCooldown):
                error_str = self._cooldown_message(error.retry_after)
            elif isinstance(error, commands.MissingRequiredArgument):
                name = (error.param.displayed_name or error.param.name).replace("_", " ")
                error_str = f"Missing {name}. Try `fish help {command.qualified_name}`."
            elif isinstance(error, commands.DisabledCommand):
                error_str = "This command is disabled."
            elif isinstance(
                error, (commands.CommandInvokeError, commands.HybridCommandError, commands.ConversionError)
            ):
                error_str = f"Something went wrong. Try again. Reference: `{error_id}`."
            else:
                error_str = self.bot.redact(str(error))
            await ctx.send(
                **notice_kwargs(ctx, error_str),
                allowed_mentions=discord.AllowedMentions.none(),
                ephemeral=ctx.interaction is not None,
            )
        except Exception as e:
            ctx.bot.logger.error(
                f"on_command_error handler itself failed: {e.__class__.__name__}: {e}"
            )
            try:
                await ctx.send(
                    **notice_kwargs(ctx, "An unexpected error occurred."),
                    ephemeral=ctx.interaction is not None,
                )
            except Exception:
                pass
        # The operations guild is reserved for private review/upload work and
        # is excluded from external error telemetry just like the other event
        # streams.  Keep the user-facing error above so a failed command still
        # receives a useful response there.
        if not expected and not is_operational_guild(ctx.guild):
            await self.bot.log_error(
                error,
                context=ctx,
                interaction=getattr(ctx, "interaction", None),
            )
