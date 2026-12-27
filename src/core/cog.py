from __future__ import annotations

from collections.abc import Iterator
from copy import copy
from typing import TYPE_CHECKING

import discord
from discord.ext import commands

# The support/operations guild hosts Fishie's private review, upload, and
# logging channels.  It is deliberately kept out of user-facing event
# automation and history listeners; the dedicated review commands still
# address these channels explicitly.
OPERATIONAL_GUILD_ID = 939497177821110272


def is_operational_guild(value: object | None) -> bool:
    """Return whether *value* identifies Fishie's private operations guild.

    ``value`` may be a guild-like object, channel/member object, or an integer
    ID.  Keeping this predicate in the shared cog module lets event cogs use
    the same guard without importing one another (and without accidentally
    coupling review/upload code to the event filter).
    """

    if value is None:
        return False
    if isinstance(value, int):
        return value == OPERATIONAL_GUILD_ID
    guild_id = getattr(value, "guild_id", None)
    if guild_id is None:
        guild = getattr(value, "guild", None)
        guild_id = getattr(guild, "id", None)
    if guild_id is None:
        guild_id = getattr(value, "id", None)
    if guild_id is None:
        return False
    try:
        return int(guild_id) == OPERATIONAL_GUILD_ID
    except (TypeError, ValueError):
        return False


if TYPE_CHECKING:
    from .bot import Fishie


class Cog(commands.Cog):
    emoji: discord.Emoji | discord.PartialEmoji
    aliases: list[str] = []
    bot: Fishie
    hidden: bool = False


def command_paths(command: object) -> Iterator[str]:
    """Visit a command and each parent from most to least specific."""
    # A shorter control must not bypass a restriction on its full command.
    for path in (
        getattr(command, "qualified_name", ""),
        getattr(command, "extras", {}).get("control", ""),
    ):
        while path:
            yield path.casefold()
            path = path.rpartition(" ")[0]


def invoked_command(ctx: commands.Context) -> commands.Command | None:
    """Resolve nested text commands without consuming the real arguments."""
    command = ctx.command
    view = copy(ctx.view)
    while isinstance(command, commands.Group):
        if not command.invoke_without_command:
            return None  # The parent parses its own arguments first.
        view.skip_ws()
        child = command.all_commands.get(view.get_word())
        if child is None:
            break
        command = child
    return command
