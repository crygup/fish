"""Discord's shallow menu, independent of text aliases and command ownership."""

from __future__ import annotations

from copy import copy
from typing import Any

import discord
from discord import app_commands

# These names describe the original registration, not necessarily a text command.
_ROUTES = {
    "settings user": "settings privacy",
    "settings server delete": "config data delete",
    "settings server restore": "config data restore",
    "tracking messages": "settings messages",
    "tracking reactions": "settings reactions",
    "timezone get": "user timezone",
    "disable": "config command disable",
    "enable": "config command enable",
    "auto-reactions": "config auto-reactions",
    "hourly-posts": "config hourly-posts",
    "albumtracks": "lastfm album-tracks",
    "artisttracks": "lastfm artist-tracks",
    "letterboxd": "films profile",
    "letterboxd profile": "films profile",
    "letterboxd import": "films import",
    "letterboxd stats": "films stats",
    "letterboxd actors": "films actors",
    "letterboxd directors": "films directors",
    "letterboxd collections": "films collections",
    "letterboxd leaderboard": "films leaderboard",
    "letterboxd popular": "films popular",
    "letterboxd activity": "films activity",
    "cover": "spotify cover",
    "dictionary": "tools define",
    "game search": "game list",
    "joins leaderboard": "leaderboard joins",
    "lock": "mod channel lock",
    "unlock": "mod channel unlock",
}
_UNDER = {
    "settings timezone": ("timezone",),
    "config prefix": ("prefix",),
    "lastfm": (
        "album",
        "artist",
        "track",
        "scrobble",
        "love",
        "unlove",
        "chart",
        "top",
        "topster",
        "streak",
        "taste",
    ),
    "films": (
        "movie",
        "show",
        "poster",
        "posters",
        "watchlist",
        "reviews",
        "actor",
        "wherewatch",
    ),
    "anilist": ("character", "reading", "watching", "recent", "voiceactor", "trace"),
    "steam": ("backlog",),
    "tools": ("choose", "synonym"),
    "mod": ("ban", "kick", "softban", "unban", "mute", "unmute", "mass"),
}
_ROOTS = {root: parent for parent, roots in _UNDER.items() for root in roots}
# Retain the original handlers for prefix users.
_TEXT_ONLY = {
    "settings tracking",
    "tracking user",
    "tracking guild",
    "settings server manage",
    "anilist settings",
    "server settings",
    "user stats",
    "user joins",
    "joins user",
    "joins global",
    "reactions",
    "purchase help",
    "sell help",
    "post repair",
}
_GROUPS = {
    "pet-points": "Manage your pairing, grow your bond and redeem Pet Points.",
    "settings": "Manage your personal preferences, privacy and saved data.",
    "config": "Configure this server's features, commands and data.",
    "config command": "Enable or disable a command in this server or a channel.",
    "config data": "Review, delete or restore this server's saved data.",
    "lastfm": "Explore Last.fm music, listening habits and charts.",
    "mod": "Moderate members and channels.",
    "mod channel": "Lock or unlock channels.",
    "tools": "Look up words and choose between options.",
    "shop buy": "Buy an item with Coins.",
    "shop sell": "Sell an item from your inventory.",
    "settings delete": "Choose exactly which data to delete.",
}


def destination(path: str) -> str | None:
    if path in _TEXT_ONLY or path.startswith(("user avatar ", "server edit ")):
        return None
    if path in _ROUTES:
        return _ROUTES[path]
    root, _, tail = path.partition(" ")
    if root == "pet":
        return "pet-points " + tail
    if root == "notify":
        return path.removesuffix(" info") if tail.endswith(" info") else None
    if path.startswith("settings delete ") and tail.split()[-1] not in {
        "account",
        "entry",
        "log",
    }:
        return None
    if path.startswith("settings server "):
        return "config " + path.removeprefix("settings server ")
    if root in {"purchase", "sell"}:
        return ("shop buy " if root == "purchase" else "shop sell ") + tail
    if root in _ROOTS:
        return _ROOTS[root] + (
            " " + tail if root in {"prefix", "timezone"} else " " + path
        )
    return path


def _new_group(path: str) -> app_commands.Group:
    guild_only = path in {"config", "mod"}
    return app_commands.Group(
        name=path.split()[-1],
        description=_GROUPS.get(path, path.title()),
        guild_only=guild_only,
        allowed_installs=app_commands.AppInstallationType(
            guild=True, user=not guild_only
        ),
        allowed_contexts=app_commands.AppCommandContext(
            guild=True, dm_channel=not guild_only, private_channel=not guild_only
        ),
        default_permissions=discord.Permissions(manage_guild=True)
        if path == "config"
        else None,
    )


def build_layout(declared: dict[str, Any]) -> dict[str, Any]:
    """Copy the presentation only. Checks, bindings, buckets and callbacks stay shared."""
    groups: dict[str, Any] = {}
    output: dict[str, Any] = {}
    leaves = []
    for root in declared.values():
        for item in (
            (root, *root.walk_commands())
            if isinstance(root, app_commands.Group)
            else (root,)
        ):
            if isinstance(item, app_commands.Group):
                groups[item.qualified_name] = item
            else:
                leaves.append(item)

    def group(path: str) -> Any:
        parent_path, _, name = path.rpartition(" ")
        parent = group(parent_path) if parent_path else None
        existing = parent.get_command(name) if parent else output.get(name)
        if existing is not None:
            if not isinstance(existing, app_commands.Group):
                raise ValueError(f"Slash command conflicts with group: {path}")
            return existing
        original = groups.get(path)
        if original is not None and path not in _GROUPS:
            result = copy(original)
            result._children = {}
        else:
            result = _new_group(path)
        if parent:
            parent.add_command(result)
        else:
            output[name] = result
        return result

    for source in leaves:
        path = destination(source.qualified_name)
        if path is None:
            continue
        parent_path, _, name = path.rpartition(" ")
        if not parent_path:
            if name in output:
                raise ValueError(f"Duplicate slash command: {name}")
            output[name] = source
            continue
        command = copy(source)
        command.name = name
        command.parent = None
        if path in {"settings restore", "game list"}:
            # Text-only arguments retain their original defaults in the hybrid parser.
            command._params = {}
            command.description = (
                "Restore data you deleted in the last 31 days."
                if path == "settings restore"
                else "Browse Fishie's minigames."
            )
        elif parent_path in {"notify", "giveaway"} or path == "config data delete":
            # Text can show help or infer the giveaway from a reply. Slash needs a target.
            command._params = {k: copy(v) for k, v in source._params.items()}
            for key, option in command._params.items():
                if key in {"category", "giveaway"} or (name != "list" and key in {"service", "item"}):
                    option.required = True
        group(parent_path).add_command(command)
    if len(output) > 100:
        raise app_commands.CommandLimitReached(guild_id=None, limit=100)
    return output


APP_PARAMETER_DESCRIPTIONS = {
    "amount": "Amount to use for this command",
    "channel": "Discord channel to use",
    "channel_name": "Channel name to use",
    "command": "Command to use",
    "command_name": "Command name to look up",
    "disabled": "Whether this setting should be disabled",
    "event": "Event type to configure",
    "guild": "Discord server to use",
    "guild_id": "Discord server ID to look up",
    "hidden": "Whether hidden entries should be included",
    "id": "Record ID to use",
    "limit": "Maximum number of results",
    "member": "Server member to view",
    "query": "Search query",
    "server": "Discord server to use",
    "size": "Grid size such as 3x3",
    "time_period": "Time period to display",
    "user": "Discord user to view",
    "username": "Account username or profile URL",
}


def describe_missing_app_parameters(command: Any) -> None:
    """Give every app-command option a useful Discord description."""
    if isinstance(command, app_commands.Group):
        for child in command.commands:
            describe_missing_app_parameters(child)
        return
    if not isinstance(command, app_commands.Command):
        return
    descriptions: dict[str, str] = {}
    for parameter in command.parameters:
        if parameter.description and parameter.description not in {
            "…",
            "No description provided",
        }:
            continue
        descriptions[parameter.name] = APP_PARAMETER_DESCRIPTIONS.get(
            parameter.name,
            f"{parameter.name.replace('_', ' ').capitalize()} for this command",
        )
    for name, description in descriptions.items():
        internal_parameter = command._params.get(name)
        if internal_parameter is not None:
            internal_parameter.description = app_commands.locale_str(description)
