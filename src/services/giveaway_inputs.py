"""Shared giveaway inputs for commands, modals, saved templates and the dashboard."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import discord
from dateutil.tz import datetime_exists
from discord.ext import commands

from utils.channel_permissions import require_channel_access
from utils.time import FutureTime, ShortTime

YEAR = 365 * 86400
STEAM = re.compile(
    r"https?://store\.steampowered\.com/app/(\d{1,10})(?:[/?#]\S*)?", re.I
)


def integer(value, label, low=0, high=2**63 - 1):
    if not isinstance(value, (str, int)) or not re.fullmatch(
        r"[0-9]{1,19}", str(value)
    ):
        raise ValueError(f"Enter a whole number for {label}.")
    if not low <= int(value) <= high:
        raise ValueError(f"Use {low:,} to {high:,} for {label}.")
    return int(value)


def boolean(value):
    if not isinstance(value, bool):
        raise ValueError("Choose on or off.")
    return value


def text(value, limit, field):
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or "\0" in value:
        raise ValueError(f"Use up to {limit:,} characters for {field}.")
    return value.strip()


def moment(value, now, zone):
    """Match reminder shorthand, Discord timestamps and local calendar expressions."""
    value = text(value, 100, "time")
    try:
        if re.match(r"\d{4}-\d\d-\d\d", value):
            result = datetime.fromisoformat(value)
            if result.tzinfo is None:
                result = result.replace(tzinfo=zone)
        elif ShortTime.compiled.fullmatch(
            value.lower()
        ) or ShortTime.discord_fmt.fullmatch(value):
            result = ShortTime(
                value if value.startswith("<") else value.lower(), now=now
            ).dt
        else:
            result = FutureTime(value, now=now.astimezone(zone), tzinfo=zone).dt
        if not datetime_exists(result):
            raise ValueError
        return result.astimezone(UTC)
    except (ValueError, OverflowError, OSError, commands.BadArgument):
        raise ValueError(
            "Choose a future time, like 2h, 3 days or tomorrow at 6pm."
        ) from None


def interval(value, label, minimum=10):
    if value in (None, "", 0, "0"):
        return 0
    if isinstance(value, str) and not value.isdecimal():
        base = datetime.now(UTC)
        value = round((moment(value, base, UTC) - base).total_seconds())
    return integer(value, label, minimum, YEAR)


def duration(seconds: int) -> str:
    parts = []
    for size, unit in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        count, seconds = divmod(seconds, size)
        if count:
            parts.append(f"{count}{unit}")
    return "".join(parts)


def schedule(form, now, zone, existing=None):
    if existing and (existing["status"] == "active" or "start" not in form):
        start = existing["starts_at"]
    elif form.get("start") and str(form["start"]).strip().casefold() != "now":
        start = moment(form["start"], now, zone)
        if not now <= start <= now + timedelta(days=365):
            raise ValueError("Choose a start within the next year.")
    else:
        start = now
    end = (
        existing["ends_at"]
        if existing and "duration" not in form
        else moment(form.get("duration"), max(start, now), zone)
    )
    if not 10 <= (end - start).total_seconds() <= YEAR or end <= now:
        raise ValueError(
            "Choose an end in the future, 10 seconds to 365 days after the start."
        )
    return start, end


def channel_for(member, channel_id, ping_role=None):
    channel = member.guild.get_channel(integer(channel_id, "channel", 1))
    if not isinstance(channel, discord.TextChannel):
        raise ValueError("Choose a text channel in this server.")
    permissions = ["send_messages", "embed_links"]
    if ping_role and not ping_role.mentionable:
        permissions.append("mention_everyone")
    try:
        require_channel_access(member, channel, *permissions)
    except commands.CommandError as exc:
        raise ValueError(str(exc)) from None
    return channel


def role_for(guild, value):
    if value in (None, "", 0, "0"):
        return None
    role = guild.get_role(integer(value, "role", 1))
    if not role or role.is_default():
        raise ValueError("Choose a role in this server.")
    return role


def winner_role(member, value):
    from extensions.moderation.custom_roles import _role_dangerous_permissions

    role = role_for(member.guild, value)
    if not role:
        raise ValueError("The winner role is missing.")
    if (
        not member.guild_permissions.manage_roles
        or not member.guild.me.guild_permissions.manage_roles
        or not role.is_assignable()
        or _role_dangerous_permissions(role)
        or (
            member.guild.owner_id != member.id
            and (
                role >= member.top_role
                or not member.guild_permissions.is_superset(role.permissions)
            )
        )
    ):
        raise ValueError("Choose a non-moderator role that you and I can both assign.")
    return role


def _roles(guild, values):
    if not isinstance(values, list) or len(values) > 10:
        raise ValueError("Choose up to 10 roles per rule.")
    return list(
        dict.fromkeys(
            integer(v, "role", 1) for v in values if role_for(guild, v) is not None
        )
    )


def options(member, values, defaults, count, duration):
    if not isinstance(values, dict):
        raise ValueError("Invalid giveaway options.")
    cfg: dict[str, Any] = {
        key: boolean(values.get(key, defaults.get(key, False)))
        for key in ("dm_winners", "drop", "exclude_previous", "require_all")
    }
    for key in ("required_roles", "excluded_roles"):
        cfg[key] = _roles(member.guild, values.get(key, []))
    if set(cfg["required_roles"]) & set(cfg["excluded_roles"]):
        raise ValueError("A required role can't also be excluded.")
    bonus = values.get("bonus_roles", {})
    if not isinstance(bonus, dict):
        raise ValueError("Choose bonus roles and extra entries.")
    _roles(member.guild, list(bonus))
    cfg["bonus_roles"] = {
        str(integer(k, "role", 1)): integer(v, "extra entries", 1, 100)
        for k, v in bonus.items()
    }
    for key in ("winner_role_id", "ping_role_id"):
        role = role_for(member.guild, values.get(key))
        cfg[key] = role.id if role else None
    if cfg["winner_role_id"]:
        winner_role(member, cfg["winner_role_id"])
    for key in ("role_seconds", "claim_seconds", "repeat_seconds"):
        cfg[key] = interval(
            values.get(key, defaults.get(key, 0)),
            key.split("_")[0] + " time",
            3600 if key == "repeat_seconds" else 10,
        )
    for key in (
        "min_account_days",
        "min_member_days",
        "min_xp",
        "min_entries",
        "max_entries",
        "coins",
    ):
        cfg[key] = integer(values.get(key, 0), key.replace("_", " "), 0, 1_000_000_000)
    if cfg["drop"] and (count != 1 or cfg["min_entries"] > 1):
        raise ValueError("Drops have one winner and no minimum.")
    if cfg["drop"]:
        cfg["bonus_roles"] = {}
    if cfg["max_entries"] and cfg["max_entries"] < max(count, cfg["min_entries"]):
        raise ValueError("Raise the entry limit or reduce the minimum.")
    if cfg["role_seconds"] and not cfg["winner_role_id"]:
        raise ValueError("Choose a winner role first.")
    if cfg["repeat_seconds"]:
        if cfg["coins"]:
            raise ValueError("Coin giveaways can't repeat.")
        if cfg["repeat_seconds"] < duration:
            raise ValueError(
                "Repeat intervals must be at least as long as the giveaway."
            )
    return cfg


def artwork(value):
    url = text(value, 1024, "image URL")
    if url:
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or re.search(r"\s", url)
        ):
            raise ValueError("Use an HTTPS image link.")
    return url
