from __future__ import annotations

import discord
from discord.ext import commands


def require_channel_access(
    actor: discord.Member | discord.User,
    channel: object,
    *required: str,
) -> None:
    """Check both parties in the destination, not just the invoking channel."""
    if not isinstance(actor, discord.Member) or not isinstance(
        channel, (discord.abc.GuildChannel, discord.Thread)
    ) or channel.guild.id != actor.guild.id:
        raise commands.BadArgument("Choose a channel in this server.")
    if isinstance(channel, discord.Thread) and channel.parent is None:
        raise commands.BadArgument("The thread's parent channel is unavailable.")
    for member, error in (
        (actor, commands.MissingPermissions),
        (channel.guild.me, commands.BotMissingPermissions),
    ):
        if member is None:
            raise error(["view_channel"])
        permissions = channel.permissions_for(member)
        missing = [
            name for name in ("view_channel", *required)
            if not getattr(permissions, name)
        ]
        if (
            isinstance(channel, discord.Thread)
            and channel.is_private()
            and not permissions.manage_threads
            and not any(item.id == member.id for item in channel.members)
            and not (channel.me and channel.me.id == member.id)
        ):
            missing.append("manage_threads")
        if missing:
            raise error(missing)
