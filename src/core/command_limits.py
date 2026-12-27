"""Command restrictions, cooldowns and file-hosting entitlements."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands

if TYPE_CHECKING:
    from .bot import Fishie


def disable_exemption(command: Any) -> str | None:
    """Recovery controls inherit their scope from the original command or cog."""
    command = getattr(command, "wrapped", command)
    root = getattr(command, "root_parent", None) or command
    cog = getattr(root, "cog", None) or getattr(root, "binding", None)
    return getattr(root, "extras", {}).get("disable_exempt") or getattr(
        cog, "disable_exempt", None
    )


def restriction_target(ctx: commands.Context) -> commands.Command:
    """Map a slash option back to its corresponding text subcommand for permission checks."""
    command = ctx.command
    assert command is not None
    option = command.extras.get("disable_subcommand_option")
    if option and ctx.interaction:
        value = getattr(ctx.interaction.namespace, option, None)
        if value:
            return ctx.bot.get_command(f"{command.qualified_name} {value}") or command
    return command


SUPPORTER_BADGE_KEY = "earned:fishie_supporter"
MANUAL_UPLOAD_RATE = 20
MANUAL_UPLOAD_PERIOD = 60.0
MANUAL_UPLOAD_COMMANDS = {"upload", "video upload", "post upload"}


def is_supporter(bot: Fishie, user_id: int) -> bool:
    # This cache contains active badges only, including unequipped ones.
    return any(
        entry.get("badge_key") == SUPPORTER_BADGE_KEY
        for entry in bot.db_cache.user_badges.get(user_id, ())
    )


def _unlimited(bot: Fishie, user_id: int) -> bool:
    if user_id in bot.command_vips or user_id == bot.config["ids"]["owner_id"]:
        return True
    if bot.owner_id or bot.owner_ids:
        return user_id == bot.owner_id or user_id in (bot.owner_ids or ())
    # Before the first is_owner() call, use the application cached at login.
    app = bot.application
    if not app:
        return False
    if not app.team:
        return user_id == app.owner.id
    return any(
        m.id == user_id
        and m.role in (discord.TeamMemberRole.admin, discord.TeamMemberRole.developer)
        for m in app.team.members
    )


def has_extended_hosting(bot: Fishie, user_id: int) -> bool:
    return _unlimited(bot, user_id) or is_supporter(bot, user_id)


class TieredCooldownMapping(commands.CooldownMapping[Any]):
    """Keep normal and double-capacity buckets separate, including shared scopes."""

    def __init__(self, base: commands.Cooldown, scope: Callable[[Any], Any]) -> None:
        super().__init__(base, scope)
        self.supporters = commands.CooldownMapping.from_cooldown(
            base.rate * 2, base.per, scope
        )

    def get_bucket(
        self, message: Any, current: float | None = None
    ) -> commands.Cooldown | None:
        bot, user_id = message.bot, message.author.id
        if _unlimited(bot, user_id):
            return None
        if is_supporter(bot, user_id):
            return self.supporters.get_bucket(message, current)
        return super().get_bucket(message, current)


def install_command_limits(command: commands.Command[Any, ..., Any]) -> None:
    # Hybrid commands also invoke the wrapped command's prepare(), so both
    # entry points use the same bucket. Reloaded commands keep their buckets.
    if command.extras.get("reward_cooldown"):
        return
    if command.cooldown and type(command._buckets) is commands.CooldownMapping:
        command._buckets = TieredCooldownMapping(
            command.cooldown, command._buckets.type
        )


def command_limits(command: Any) -> list[dict[str, Any]]:
    """Describe the actual base limits applied on this command path."""
    chain: list[commands.Command[Any, ..., Any]]
    if isinstance(command, commands.Command):
        chain = [
            parent
            for parent in reversed(command.parents)
            if not parent.invoke_without_command
        ]
        chain.append(command)
    else:
        # Slash subcommands do not invoke the text group's callback.
        wrapped = getattr(command, "wrapped", None)
        if wrapped is None:
            return []
        chain = [wrapped]
    limits = []
    for item in chain:
        if item.cooldown:
            scope = item._buckets.type
            limits.append(
                {
                    "rate": item.cooldown.rate,
                    "per": item.cooldown.per,
                    "scope": "global"
                    if scope is commands.BucketType.default
                    else getattr(scope, "name", "custom"),
                }
            )
            if item.extras.get("reward_cooldown"):
                limits[-1]["reward"] = True
        if item.qualified_name in MANUAL_UPLOAD_COMMANDS:
            limits.append(
                {
                    "rate": MANUAL_UPLOAD_RATE,
                    "per": MANUAL_UPLOAD_PERIOD,
                    "scope": "member",
                    "unit": "files",
                }
            )
    return limits
