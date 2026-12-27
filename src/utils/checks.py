from __future__ import annotations

from typing import TYPE_CHECKING

from discord.ext import commands

if TYPE_CHECKING:
    from extensions.context import Context


def interaction_only():
    def predicate(ctx: Context):
        if ctx.interaction:
            return True

        raise commands.BadArgument("Use the slash command instead.")

    return commands.check(predicate)


def require_lastfm(ctx: Context, user_id: int | None = None) -> str:
    """Get a linked listener without prompting users to link someone else's account."""
    target = user_id if user_id is not None else ctx.author.id
    username = ctx.bot.db_cache.lastfm.get(target)
    if username:
        return username
    if target != ctx.author.id:
        raise commands.BadArgument("They haven't linked Last.fm.")
    raise commands.BadArgument("Link Last.fm with `fish accounts`.")


def lastfm_command():
    def predicate(ctx: Context):
        require_lastfm(ctx)
        return True

    return commands.check(predicate)
