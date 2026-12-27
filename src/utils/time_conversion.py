"""Convert wall times using the same saved zones and locations as `timezone`."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

import discord
from dateutil import tz
from discord.ext import commands

from .unit_conversion import ConversionError

_TIME = re.compile(
    r"^(?:(noon|midnight)|(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?)(?=\s|$)",
    re.I,
)
_DAY = re.compile(
    r"(?<!\S)(?:on )?(today|tomorrow|yesterday|\d{4}-\d\d-\d\d)(?: at)?(?!\S)", re.I
)
_SELF = {"me", "my", "myself", "my time", "my timezone", "my time zone", "local"}
_REGIONS = {
    alias: region + " Time"
    for region in ("Eastern", "Central", "Mountain", "Pacific")
    for alias in (region.casefold(), region[0].lower() + "t")
}


class MissingTimezone(ConversionError):
    """The requester needs to set a timezone before converting."""


class UnknownTimezone(ConversionError):
    """Neither an exact location nor an unambiguous member matched."""


@dataclass(frozen=True)
class TimeRequest:
    clock: time
    source: str
    target: str
    day: str = ""


def parse_time_conversion(expression: str) -> TimeRequest | None:
    """Parse e.g. '1pm PST', '16:00 me to @friend', 'noon Tokyo to UTC'."""
    text = " ".join(expression.split())
    if "://" in text or len(text) > 240:
        return None
    day = ""
    if match := _DAY.search(text):
        day = match[1].casefold()
        text = (text[: match.start()] + text[match.end() :]).strip()
    match = _TIME.match(text)
    if not match:
        return None
    word, hour, minute, suffix = match.groups()
    if word:
        clock = time(12 if word.casefold() == "noon" else 0)
    else:
        if not (minute or suffix):
            return None
        h, m = int(hour), int(minute or 0)
        if h > 23 or m > 59 or (suffix and not 1 <= h <= 12):
            raise ConversionError("Use a time like 4pm or 16:00.")
        if suffix:
            h = h % 12 + (12 if suffix[0].lower() == "p" else 0)
        clock = time(h, m)

    rest = text[match.end() :].strip()
    if not rest:
        return None
    parts = re.split(r"\b(?:to|into)\s+|→|->", rest, maxsplit=1, flags=re.I)
    if len(parts) == 1:
        parts = re.split(r"\s+(?:in|for)\s+", rest, maxsplit=1, flags=re.I)
    source = re.sub(r"^(?:from|in|for)\s+", "", parts[0].strip(), flags=re.I)
    target = parts[1].strip() if len(parts) == 2 else "me"
    if not target:
        raise ConversionError("Choose a destination timezone.")
    return TimeRequest(clock, source or "me", target, day)


def time_label(value: datetime) -> str:
    label = value.tzname()
    if (
        not label
        or label.startswith(("+", "-"))
        or (label == "UTC" and value.utcoffset())
    ):
        offset = value.strftime("%z")
        label = f"UTC{offset[:3]}:{offset[3:]}"
    return f"{value.strftime('%I:%M %p').lstrip('0')} {label}"


@dataclass(frozen=True)
class TimeResult:
    source: datetime
    target: datetime
    person: str

    @property
    def rollover(self) -> str:
        days = (self.target.date() - self.source.date()).days
        if days == 1:
            return " the next day"
        if days == -1:
            return " the previous day"
        return f" on {self.target:%b %d}" if days else ""

    def equation(self) -> str:
        who = f" for {self.person}" if self.person else ""
        return (
            f"{time_label(self.source)} = {time_label(self.target)}{self.rollover}{who}"
        )


def _member(ctx: Any, query: str) -> Any:
    if not ctx.guild:
        return None
    ref = re.fullmatch(r"<@!?(\d+)>|(\d{15,20})", query)
    if ref:
        candidates = [ctx.guild.get_member(int(ref[1] or ref[2]))]
    else:
        name = query.removeprefix("@").casefold()
        candidates = [
            member
            for member in ctx.guild.members
            if name
            in (
                member.name.casefold(),
                member.display_name.casefold(),
                (member.global_name or "").casefold(),
            )
        ]
    channel = ctx.channel
    if isinstance(channel, discord.Thread) and channel.is_private():
        thread_members = {m.id for m in channel.members}
        visible = [m for m in candidates if m and m.id in thread_members]
    else:
        visible = [
            m for m in candidates if m and channel.permissions_for(m).view_channel
        ]
    return visible[0] if len(visible) == 1 else None


async def _zone(
    ctx: Any, query: str, resolve_member: Callable[[str], Awaitable[Any]] | None
) -> tuple[tzinfo, str]:
    tools = ctx.bot.tools
    key = query.casefold()
    if key in _SELF:
        member = ctx.author
    elif key == "fishie":
        return UTC, "fishie"
    else:
        # Don't interpret mentions as cities. Resolve common zone abbreviations
        # before matching usernames, e.g. a user named "pst".
        explicit = query.startswith(("@", "<@")) or query.isdecimal()
        # A person's name shouldn't cause a scan of every city's translations.
        matches = (
            []
            if explicit
            else tools.resolve_timezones(
                _REGIONS.get(key, query), include_alternates=False
            )
        )
        if matches:
            if len(matches) > 1:
                defaults = {
                    city.casefold(): zone for city, zone in tools.DEFAULT_TIMEZONES
                }
                if key not in defaults:
                    raise ConversionError(
                        "That location has several timezones. Use a city or timezone instead."
                    )
                matches = [m for m in matches if m.key == defaults[key]]
            if matches and (info := tz.gettz(matches[0].key)):
                return info, ""
        member = await resolve_member(query) if resolve_member else _member(ctx, query)
        if not member:
            raise UnknownTimezone(
                "I couldn't match that timezone or person. Try a city or @mention."
            )

    if member.id == ctx.bot.user.id:
        return UTC, "fishie"
    own = member.id == ctx.author.id
    saved = await tools.get_timezone(member.id)
    info = tz.gettz(saved) if saved else None
    if not info:
        if own:
            raise MissingTimezone("Set your timezone first with `timezone set <city>`.")
        raise ConversionError("They haven't set their timezone yet.")
    name = discord.utils.escape_mentions(
        discord.utils.escape_markdown(member.display_name)
    )
    return info, "you" if own else name


async def convert_time(
    ctx: Any,
    request: TimeRequest,
    *,
    resolve_member: Callable[[str], Awaitable[Any]] | None = None,
) -> TimeResult:
    command = ctx.bot.get_command("timezone")
    try:
        allowed = ctx.bot.tools and command and await command.can_run(ctx)
    except commands.CommandError:
        allowed = False
    if not allowed:
        raise ConversionError("Timezones aren't available here.")
    source, _ = await _zone(ctx, request.source, resolve_member)
    target, label = await _zone(ctx, request.target, resolve_member)
    sent = ctx.message.edited_at or ctx.message.created_at
    try:
        day = sent.astimezone(source).date()
        if request.day and request.day[0].isdigit():
            day = date.fromisoformat(request.day)
        elif request.day:
            day += timedelta(
                days={"yesterday": -1, "today": 0, "tomorrow": 1}[request.day]
            )
        local = datetime.combine(day, request.clock, source)
        if not tz.datetime_exists(local):
            raise ConversionError("That time is skipped when the clocks move forward.")
        if tz.datetime_ambiguous(local):
            raise ConversionError(
                "That time happens twice. Use a UTC offset to pick which one."
            )
        return TimeResult(local, local.astimezone(target), label)
    except ConversionError:
        raise
    except (OverflowError, ValueError, KeyError) as error:
        raise ConversionError("Use a valid date like 2026-12-25.") from error
