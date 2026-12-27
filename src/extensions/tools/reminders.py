from __future__ import annotations

import asyncio
import datetime
import re
import textwrap
from collections.abc import Mapping
from copy import copy
from typing import TYPE_CHECKING, Any, NamedTuple, Optional, Sequence, cast

import asyncpg
import dateutil.tz
import discord
from cachetools import TTLCache
from dateutil.zoneinfo import get_zonefile_instance
from discord import app_commands
from discord.ext import commands
from typing_extensions import Annotated

from core import Cog
from core.responses import Reply, Responses
from utils import FieldPageSource, Pager, formats, fuzzy, time
from utils.timezone_locations import OfflineLocationResolver

if TYPE_CHECKING:
    from typing_extensions import Self

    from core.bot import Fishie
    from extensions.context import Context


class TimeZone(NamedTuple):
    label: str
    key: str

    @classmethod
    async def convert(cls, ctx: Context, argument: str) -> TimeZone:
        assert isinstance(ctx.cog, Reminder)
        timezones = ctx.cog.resolve_timezones(argument)
        if not timezones:
            raise commands.BadArgument(f"Could not find timezone for {argument!r}")
        if len(timezones) == 1:
            return timezones[0]
        return await choose_timezone(ctx, timezones)

    def to_choice(self) -> app_commands.Choice[str]:
        return app_commands.Choice(name=self.label[:100], value=self.key)


_REMINDER_JSON_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_RETRY_DELAYS = (30, 120, 600, 3600, 21600)


def _reminder_json_filters(kwargs: Mapping[str, Any], *, start: int = 2) -> list[str]:
    """Validate interpolated JSON path keys; the caller binds the values."""

    predicates: list[str] = []
    for index, key in enumerate(kwargs, start=start):
        if not isinstance(key, str) or _REMINDER_JSON_KEY_RE.fullmatch(key) is None:
            raise ValueError(
                "Reminder lookup keys must contain only letters, numbers, and underscores."
            )
        predicates.append(f"extra #>> ARRAY['kwargs', '{key}'] = ${index}")
    return predicates


class TimeZoneChoiceButton(discord.ui.Button["TimeZoneDisambiguatorView"]):
    def __init__(self, timezone: TimeZone, *, row: int) -> None:
        super().__init__(label=timezone.label[:80], row=row)
        self.timezone = timezone

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.selected = self.timezone
        await interaction.response.defer()
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            pass
        self.view.stop()


class TimeZonePageButton(discord.ui.Button["TimeZoneDisambiguatorView"]):
    def __init__(self, *, direction: int, disabled: bool) -> None:
        label = "Previous" if direction < 0 else "Next"
        emoji = (
            "\N{BLACK LEFT-POINTING TRIANGLE}"
            if direction < 0
            else "\N{BLACK RIGHT-POINTING TRIANGLE}"
        )
        super().__init__(label=label, emoji=emoji, row=4, disabled=disabled)
        self.direction = direction

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        self.view.page += self.direction
        self.view.render()
        await interaction.response.edit_message(
            content=self.view.content, view=self.view
        )


class TimeZoneDisambiguatorView(discord.ui.View):
    PAGE_SIZE = 20

    def __init__(self, ctx: Context, timezones: list[TimeZone]) -> None:
        super().__init__(timeout=60)
        self.ctx = ctx
        self.timezones = timezones
        self.page = 0
        self.selected: Optional[TimeZone] = None
        self.message: Optional[discord.Message] = None
        self.render()

    @property
    def page_count(self) -> int:
        return max(1, (len(self.timezones) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    @property
    def content(self) -> str:
        suffix = (
            f" (page {self.page + 1}/{self.page_count})" if self.page_count > 1 else ""
        )
        return f"That location uses multiple timezones. Which one did you mean?{suffix}"

    def render(self) -> None:
        self.clear_items()
        start = self.page * self.PAGE_SIZE
        for index, timezone in enumerate(
            self.timezones[start : start + self.PAGE_SIZE]
        ):
            self.add_item(TimeZoneChoiceButton(timezone, row=index // 5))
        if self.page_count > 1:
            self.add_item(TimeZonePageButton(direction=-1, disabled=self.page == 0))
            self.add_item(
                TimeZonePageButton(
                    direction=1, disabled=self.page == self.page_count - 1
                )
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            "This timezone selection is not for you.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        if self.message is None:
            return
        try:
            await self.message.edit(view=None)
        except discord.HTTPException:
            pass


async def choose_timezone(ctx: Context, timezones: list[TimeZone]) -> TimeZone:
    view = TimeZoneDisambiguatorView(ctx, timezones)
    view.message = await ctx.send(view.content, view=view, ephemeral=True)
    await view.wait()
    if view.selected is None:
        raise commands.BadArgument("Timezone selection timed out.")
    return view.selected


class Timer:
    __slots__ = ("args", "kwargs", "event", "id", "created_at", "expires", "timezone")

    def __init__(self, *, record: asyncpg.Record):
        self.id: int = record["id"]

        extra = record["extra"]
        self.args: Sequence[Any] = extra.get("args", [])
        self.kwargs: dict[str, Any] = extra.get("kwargs", {})
        self.event: str = record["event"]
        # PostgreSQL returns timezone-aware UTC values for reminder timestamps.
        self.created_at: datetime.datetime = record["created"]
        self.expires: datetime.datetime = record["expires"]
        self.timezone: str = record["timezone"]

    @classmethod
    def temporary(
        cls,
        *,
        expires: datetime.datetime,
        created: datetime.datetime,
        event: str,
        args: Sequence[Any],
        kwargs: dict[str, Any],
        timezone: str,
    ) -> Self:
        pseudo = {
            "id": None,
            "extra": {"args": args, "kwargs": kwargs},
            "event": event,
            "created": created,
            "expires": expires,
            "timezone": timezone,
        }
        return cls(record=pseudo)  # type: ignore

    def __eq__(self, other: object) -> bool:
        try:
            return self.id == other.id  # type: ignore
        except AttributeError:
            return False

    def __hash__(self) -> int:
        return hash(self.id)

    @property
    def human_delta(self) -> str:
        # Temporary and older timers may have naive UTC creation times.
        created_at = self.created_at.replace(tzinfo=datetime.timezone.utc)
        return discord.utils.format_dt(created_at, "R")

    @property
    def author_id(self) -> Optional[int]:
        if self.args:
            return int(self.args[0])
        return None

    def __repr__(self) -> str:
        return f"<Timer created={self.created_at} expires={self.expires} event={self.event}>"


UTC_OFFSET_RE = re.compile(
    r"^(?:UTC|GMT)\s*(?P<sign>[+-])\s*(?P<hours>\d{1,2})(?::?(?P<minutes>\d{2}))?$",
    re.IGNORECASE,
)


def parse_utc_offset(argument: str) -> Optional[TimeZone]:
    match = UTC_OFFSET_RE.fullmatch(argument.strip())
    if match is None:
        return None

    hours = int(match["hours"])
    minutes = int(match["minutes"] or 0)
    if hours > 14 or minutes > 59 or (hours == 14 and minutes != 0):
        return None

    sign = match["sign"]
    key = f"UTC{sign}{hours:02d}:{minutes:02d}"
    return TimeZone(label=key, key=key)


async def _prepare_reminder_dm(
    cog: Reminder, interaction: discord.Interaction
) -> tuple[discord.DMChannel | None, bool]:
    """Resolve the destination before persisting a private reminder."""
    deferred = False
    try:
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)
            deferred = True
    except (discord.HTTPException, discord.InteractionResponded):
        # A wrapper may already have acknowledged the interaction.
        pass
    return await cog._author_dm(interaction.user.id), deferred


async def _respond_in_dm(
    cog: Reminder,
    interaction: discord.Interaction,
    author_dm: discord.DMChannel | None,
    deferred: bool,
    response: str,
    *,
    validation: bool = False,
) -> None:
    if author_dm is not None:
        try:
            await author_dm.send(response)
        except discord.HTTPException:
            cog.bot.logger.warning(
                "Could not send reminder %s to user DM %s",
                "validation error" if validation else "acknowledgement",
                interaction.user.id,
                exc_info=True,
            )
        else:
            if deferred:
                try:
                    await interaction.delete_original_response()
                except discord.HTTPException:
                    pass
            return
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(response, ephemeral=True)
    except (discord.HTTPException, discord.InteractionResponded):
        cog.bot.logger.warning(
            "Could not acknowledge reminder %s for user %s",
            "validation error" if validation else "interaction",
            interaction.user.id,
            exc_info=True,
        )


class Reminder(Cog):
    """Reminders to do something."""

    DEFAULT_TIMEZONES = (
        ("Eastern Time", "America/New_York"),
        ("Central Time", "America/Chicago"),
        ("Mountain Time", "America/Denver"),
        ("Pacific Time", "America/Los_Angeles"),
        ("India", "Asia/Kolkata"),
        ("Istanbul", "Europe/Istanbul"),
        ("Moscow", "Europe/Moscow"),
        ("London", "Europe/London"),
        ("Paris", "Europe/Paris"),
        ("Madrid", "Europe/Madrid"),
        ("Berlin", "Europe/Berlin"),
        ("Athens", "Europe/Athens"),
        ("Kyiv", "Europe/Kyiv"),
        ("Rome", "Europe/Rome"),
        ("Amsterdam", "Europe/Amsterdam"),
        ("Warsaw", "Europe/Warsaw"),
        ("Toronto", "America/Toronto"),
        ("Brisbane", "Australia/Brisbane"),
        ("Sydney", "Australia/Sydney"),
        ("S\N{LATIN SMALL LETTER A WITH TILDE}o Paulo", "America/Sao_Paulo"),
        ("Tokyo", "Asia/Tokyo"),
        ("Shanghai", "Asia/Shanghai"),
    )

    def __init__(self, bot: Fishie):
        self._timezone_cache = TTLCache[int, Optional[str]](maxsize=128, ttl=300)
        self.bot: Fishie = bot
        self._have_data = asyncio.Event()
        self._current_timer: Optional[Timer] = None
        self._task: asyncio.Task[None] | None = None
        self._deliveries: set[asyncio.Task[None]] = set()
        if not bot.is_legacy_bot:
            self._task = bot.loop.create_task(self.dispatch_timers())
        self.valid_timezones: set[str] = set(get_zonefile_instance().zones)
        self._timezone_aliases: dict[str, str] = {
            "Eastern Time": "America/New_York",
            "Central Time": "America/Chicago",
            "Mountain Time": "America/Denver",
            "Pacific Time": "America/Los_Angeles",
            # (Unfortunately) special case American timezone abbreviations
            "EST": "America/New_York",
            "CST": "America/Chicago",
            "MST": "America/Denver",
            "PST": "America/Los_Angeles",
            "EDT": "America/New_York",
            "CDT": "America/Chicago",
            "MDT": "America/Denver",
            "PDT": "America/Los_Angeles",
            "AKST": "America/Anchorage",
            "AKDT": "America/Anchorage",
            "HST": "Pacific/Honolulu",
            "GMT": "UTC",
            "BST": "Europe/London",
            "CET": "Europe/Paris",
            "CEST": "Europe/Paris",
            "EET": "Europe/Athens",
            "EEST": "Europe/Athens",
            "AEST": "Australia/Sydney",
            "AEDT": "Australia/Sydney",
            "ACST": "Australia/Adelaide",
            "ACDT": "Australia/Adelaide",
            "AWST": "Australia/Perth",
            "JST": "Asia/Tokyo",
            "KST": "Asia/Seoul",
            "NZST": "Pacific/Auckland",
            "NZDT": "Pacific/Auckland",
        }
        self._default_timezones = [
            app_commands.Choice(name=label, value=key)
            for label, key in self.DEFAULT_TIMEZONES
        ]
        self._location_resolver = OfflineLocationResolver()

    @property
    def display_emoji(self) -> discord.PartialEmoji:
        return discord.PartialEmoji(name="\N{ALARM CLOCK}")

    @staticmethod
    def _interaction_requires_author_dm(interaction: discord.Interaction) -> bool:
        """Return whether a slash reminder cannot be delivered to its source.

        User-installed application commands can be invoked from a private or
        group DM that Fishie is not a member of.  Discord still delivers the
        interaction, but the interaction follow-up webhook cannot post back to
        that channel.  A normal DM with Fishie is messageable and should keep
        using the interaction channel.
        """

        if interaction.guild_id is not None:
            return False

        channel = interaction.channel
        if channel is None:
            return True

        # Group DMs are never messageable by an app that is not a participant.
        if isinstance(channel, discord.GroupChannel):
            return True

        if isinstance(channel, discord.DMChannel):
            # Discord may omit recipients in interaction payloads.  In that
            # case we cannot prove this is Fishie's DM, so use the author's DM
            # rather than risking an invalid follow-up.
            recipient = channel.recipient
            return recipient is None or recipient.id != interaction.user.id

        # Unknown private-channel implementations (or partial channels) are
        # safest to treat as inaccessible and route through the author's DM.
        return True

    async def _author_dm(self, author_id: int) -> Optional[discord.DMChannel]:
        """Resolve the author's DM channel for reminders.

        ``get_user`` is usually populated, but reminders survive restarts, so
        fall back to ``fetch_user`` before creating the DM channel.
        """

        user = self.bot.get_user(author_id)
        if user is None:
            try:
                user = await self.bot.fetch_user(author_id)
            except discord.HTTPException:
                return None

        try:
            return await user.create_dm()
        except discord.HTTPException:
            return None

    def cog_unload(self) -> None:
        if self._task is not None:
            self._task.cancel()
        for task in self._deliveries:
            task.cancel()

    async def get_timezone(self, user_id: int, /) -> Optional[str]:
        if user_id in self._timezone_cache:
            return self._timezone_cache[user_id]
        query = "SELECT timezone from user_settings WHERE user_id = $1;"
        record = await self.bot.pool.fetchrow(query, user_id)
        # Older installations default every new settings row to 'UTC', even
        # when the user has never set a timezone. Reserve Etc/UTC for opt-ins.
        stored = record["timezone"] if record else None
        zone = None if stored == "UTC" else "UTC" if stored == "Etc/UTC" else stored
        self._timezone_cache[user_id] = zone
        return zone

    async def get_tzinfo(self, user_id: int, /) -> datetime.tzinfo:
        tz = await self.get_timezone(user_id)
        if tz is None:
            return datetime.timezone.utc
        return dateutil.tz.gettz(tz) or datetime.timezone.utc

    async def save_timezone(
        self, user_id: int, zone: str, *, only_if_unset: bool = False
    ) -> bool:
        saved = await self.bot.pool.fetchval(
            """INSERT INTO user_settings (user_id, timezone)
               VALUES ($1, $2)
               ON CONFLICT (user_id) DO UPDATE SET timezone = EXCLUDED.timezone
               WHERE NOT $3 OR user_settings.timezone IS NULL OR user_settings.timezone = 'UTC'
               RETURNING timezone""",
            user_id,
            "Etc/UTC" if zone == "UTC" else zone,
            only_if_unset,
        )
        self._timezone_cache.pop(user_id, None)
        return saved is not None

    def resolve_timezones(
        self, query: str, *, include_alternates: bool = True
    ) -> list[TimeZone]:
        offset = parse_utc_offset(query)
        if offset is not None:
            return [offset]

        query_folded = query.strip().casefold()
        aliases = {
            label.casefold(): TimeZone(label=label, key=key)
            for label, key in self._timezone_aliases.items()
        }
        alias = aliases.get(query_folded)
        if alias is not None:
            return [alias]

        timezone_names = {
            timezone.casefold(): timezone for timezone in self.valid_timezones
        }
        timezone = timezone_names.get(query_folded)
        if timezone is not None:
            return [TimeZone(label=timezone, key=timezone)]

        return [
            TimeZone(label=match.label, key=match.timezone)
            for match in self._location_resolver.resolve(
                query, limit=100, include_alternates=include_alternates
            )
        ]

    def find_timezones(self, query: str) -> list[TimeZone]:
        exact = self.resolve_timezones(query)
        if exact:
            return exact

        if "/" in query:
            return [
                TimeZone(key=timezone, label=timezone)
                for timezone in fuzzy.finder(query, self.valid_timezones)
            ]

        locations = self._location_resolver.search(query)
        if locations:
            return [
                TimeZone(label=match.label, key=match.timezone) for match in locations
            ]

        keys = fuzzy.finder(query, self._timezone_aliases.keys())
        return [
            TimeZone(label=label, key=self._timezone_aliases[label]) for label in keys
        ]

    async def wait_for_active_timers(self) -> Timer:
        while True:
            # Clear before querying so an insert racing with the query always
            # leaves the event set and cannot strand the dispatcher. A pooled
            # connection is held only by the query, never by the idle wait.
            self._have_data.clear()
            row = await self.bot.pool.fetchrow("""
                SELECT id, event, extra, created, timezone,
                       GREATEST(expires, (extra->>'retry_at')::timestamptz) AS expires
                FROM reminders
                WHERE event = 'reminder' AND expires IS NOT NULL
                  AND NOT (extra ? 'delivery_failed')
                ORDER BY expires, id LIMIT 1
            """)
            if row is not None:
                return Timer(record=row)
            self._current_timer = None
            try:
                await asyncio.wait_for(self._have_data.wait(), timeout=3600)
            except asyncio.TimeoutError:
                pass

    async def call_timer(self, timer: Timer) -> None:
        # Claim only a still-present, due reminder. A process killed mid-send
        # leaves the record available again after the short lease expires.
        row = await self.bot.pool.fetchrow(
            """UPDATE reminders SET extra = extra || jsonb_build_object(
                   'retry_at', now() + interval '2 minutes',
                   'delivery_attempt', COALESCE((extra->>'delivery_attempt')::int, 0) + 1)
               WHERE id=$1 AND event='reminder' AND NOT (extra ? 'delivery_failed')
                 AND GREATEST(expires, (extra->>'retry_at')::timestamptz) <= now()
               RETURNING *""",
            timer.id,
        )
        if row is None:
            return
        # A note-only edit may have committed since the scheduler woke up.
        # Deliver exactly the version claimed by this UPDATE.
        task = asyncio.create_task(
            self._finish_delivery(Timer(record=row), row["extra"]["delivery_attempt"])
        )
        self._deliveries.add(task)
        task.add_done_callback(self._deliveries.discard)

    async def _finish_delivery(self, timer: Timer, attempt: int) -> None:
        try:
            try:
                async with asyncio.timeout(60):
                    delivered = await self._deliver_reminder(timer)
            except Exception:
                self.bot.logger.exception("Reminder %s delivery failed", timer.id)
                delivered = False
            if delivered:
                await self.bot.pool.execute(
                    "DELETE FROM reminders WHERE id=$1 AND (extra->>'delivery_attempt')::int=$2",
                    timer.id,
                    attempt,
                )
            elif attempt <= len(_RETRY_DELAYS):
                await self.bot.pool.execute(
                    """UPDATE reminders SET extra = extra || jsonb_build_object(
                           'retry_at', now() + $3::interval)
                       WHERE id=$1 AND (extra->>'delivery_attempt')::int=$2""",
                    timer.id,
                    attempt,
                    datetime.timedelta(seconds=_RETRY_DELAYS[attempt - 1]),
                )
            else:
                # Keep undeliverable reminders visible to their owner until
                # explicitly removed, without retrying forever.
                await self.bot.pool.execute(
                    """UPDATE reminders SET extra = extra || '{"delivery_failed":true}'::jsonb
                       WHERE id=$1 AND (extra->>'delivery_attempt')::int=$2""",
                    timer.id,
                    attempt,
                )
                self.bot.logger.warning(
                    "Reminder %s exhausted delivery retries", timer.id
                )
        except Exception:
            self.bot.logger.exception(
                "Could not save reminder %s delivery result", timer.id
            )
        finally:
            self._have_data.set()

    async def dispatch_timers(self) -> None:
        await self.bot.wait_until_ready()
        backoff = 1.0
        while not self.bot.is_closed():
            try:
                if len(self._deliveries) >= 8:
                    await asyncio.wait(
                        self._deliveries, return_when=asyncio.FIRST_COMPLETED
                    )
                timer = self._current_timer = await self.wait_for_active_timers()
                now = discord.utils.utcnow()
                delay = max(0.0, (timer.expires - now).total_seconds())
                if delay:
                    try:
                        await asyncio.wait_for(
                            self._have_data.wait(), timeout=min(delay, 3600.0)
                        )
                    except asyncio.TimeoutError:
                        pass
                    if self._have_data.is_set() or delay > 3600.0:
                        continue
                await self.call_timer(timer)
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception:
                self.bot.logger.exception("Reminder dispatcher failed; retrying")
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def get_timer(self, event: str, /, **kwargs: Any) -> Optional[Timer]:
        r"""Gets a timer from the database.

        Note you cannot find a database by its expiry or creation time.

        Parameters
        -----------
        event: str
            The name of the event to search for.
        \*\*kwargs
            Keyword arguments to search for in the database.

        Returns
        --------
        Optional[:class:`Timer`]
            The timer if found, otherwise None.
        """

        filtered_clause = _reminder_json_filters(kwargs)
        query = f"SELECT * FROM reminders WHERE event = $1 AND {' AND '.join(filtered_clause)} LIMIT 1"
        record = await self.bot.pool.fetchrow(query, event, *kwargs.values())
        return Timer(record=record) if record else None

    async def delete_timer(self, event: str, /, **kwargs: Any) -> None:
        r"""Deletes a timer from the database.

        Note you cannot find a database by its expiry or creation time.

        Parameters
        -----------
        event: str
            The name of the event to search for.
        \*\*kwargs
            Keyword arguments to search for in the database.
        """

        filtered_clause = _reminder_json_filters(kwargs)
        query = f"DELETE FROM reminders WHERE event = $1 AND {' AND '.join(filtered_clause)} RETURNING id"
        record: Any = await self.bot.pool.fetchrow(query, event, *kwargs.values())

        # if the current timer is being deleted
        if (
            record is not None
            and self._current_timer
            and self._current_timer.id == record["id"]
        ):
            self._have_data.set()

    async def create_timer(
        self, when: datetime.datetime, event: str, /, *args: Any, **kwargs: Any
    ) -> Timer:
        r"""Creates a timer.

        Parameters
        -----------
        when: datetime.datetime
            When the timer should fire.
        event: str
            The timer type. Only 'reminder' is dispatched here.
        \*args
            Arguments to pass to the event
        \*\*kwargs
            Keyword arguments to pass to the event
        created: datetime.datetime
            Special keyword-only argument to use as the creation time.
            Should make the timedeltas a bit more consistent.
        timezone: str
            Timezone metadata stored with the supplied UTC-normalized deadline.

        Note
        ------
        Arguments and keyword arguments must be JSON serialisable.

        Returns
        --------
        :class:`Timer`
        """

        pool = self.bot.pool

        try:
            now = kwargs.pop("created")
        except KeyError:
            now = discord.utils.utcnow()

        timezone_name = kwargs.pop("timezone", "UTC")
        when = (
            when.astimezone(datetime.timezone.utc)
            if when.tzinfo is not None
            else when.replace(tzinfo=datetime.timezone.utc)
        )
        now = (
            now.astimezone(datetime.timezone.utc)
            if now.tzinfo is not None
            else now.replace(tzinfo=datetime.timezone.utc)
        )

        query = """INSERT INTO reminders (event, extra, expires, created, timezone)
                   VALUES ($1, $2::jsonb, $3, $4, $5)
                   RETURNING id, event, extra, expires, created, timezone;
                """

        row = await pool.fetchrow(
            query, event, {"args": args, "kwargs": kwargs}, when, now, timezone_name
        )

        if row is None:
            raise commands.BadArgument("No results.")

        self._have_data.set()
        return Timer(record=row)

    async def save_message_reminder(
        self, ctx: Context, when: datetime.datetime, note: str, zone: str
    ) -> Timer | str:
        if not ctx.is_command_edit:
            timer = await self.create_timer(
                when,
                "reminder",
                ctx.author.id,
                ctx.channel.id,
                note,
                created=ctx.message.created_at,
                message_id=ctx.message.id,
                source_command=ctx.command.qualified_name,
                timezone=zone,
            )
            ctx.allow_command_edits(target=timer.id)
            return timer

        # UserFriendlyTime starts at message.created_at, not edited_at. The
        # latter is only an ordering token to reject a slower, older edit.
        if not ctx.edit_target or not ctx.message.edited_at:
            return "send a new message to set a reminder"
        if when <= discord.utils.utcnow():
            return "that time has already passed, so i didn't change the reminder"
        row = await self.bot.pool.fetchrow(
            """UPDATE reminders
               SET expires=$5, timezone=$6,
                   extra=jsonb_set(extra, '{args,2}', to_jsonb($7::text))
                         || jsonb_build_object('edited_at', $8::timestamptz)
               WHERE id=$1 AND event='reminder' AND extra #>> '{args,0}'=$2
                 AND extra #>> '{args,1}'=$3 AND extra #>> '{kwargs,message_id}'=$4
                 AND expires > clock_timestamp() AND $5 > clock_timestamp()
                 AND NOT (extra ? 'delivery_attempt') AND NOT (extra ? 'delivery_failed')
                 AND (NOT (extra ? 'edited_at') OR (extra->>'edited_at')::timestamptz < $8)
               RETURNING *""",
            ctx.edit_target,
            str(ctx.author.id),
            str(ctx.channel.id),
            str(ctx.message.id),
            when,
            zone,
            note,
            ctx.message.edited_at,
        )
        if row is None:
            return "that reminder is no longer pending"
        self._have_data.set()
        return Timer(record=row)

    async def record_reminder_reply(self, ctx: Context, reply_id: int) -> None:
        await self.bot.pool.execute(
            """UPDATE reminders
               SET extra=jsonb_set(extra, '{kwargs,confirmation_id}', to_jsonb($2::bigint))
               WHERE id=$1 AND event='reminder' AND extra #>> '{kwargs,message_id}'=$3
                 AND extra #> '{kwargs,confirmation_id}' IS DISTINCT FROM to_jsonb($2::bigint)""",
            ctx.edit_target,
            reply_id,
            str(ctx.message.id),
        )

    def prepare_command_edit(self, ctx: Context) -> bool:
        if not ctx.edit_target or ctx.command != self.reminder:
            return False
        # A reminder edit must never turn into delete, clear, list or an alias.
        view = copy(ctx.view)
        view.skip_ws()
        return view.get_word() not in self.reminder.all_commands

    async def restore_reminder_edit(self, message: discord.Message) -> Responses | None:
        text = message.content.casefold()
        if "remind" not in text and "timer" not in text:
            return None
        row = await self.bot.pool.fetchrow(
            """SELECT id, extra->'kwargs' AS options,
                      (extra->>'edited_at')::timestamptz AS edited_at
               FROM reminders
               WHERE event='reminder' AND extra #>> '{args,0}'=$1
                 AND extra #>> '{args,1}'=$2 AND extra #>> '{kwargs,message_id}'=$3
                 AND expires > now() AND NOT (extra ? 'delivery_attempt')
                 AND NOT (extra ? 'delivery_failed')
               ORDER BY id DESC LIMIT 1""",
            str(message.author.id),
            str(message.channel.id),
            str(message.id),
        )
        if row is None:
            return None
        options = row["options"]
        state = Responses(
            author_id=message.author.id,
            editable=True,
            edit_target=row["id"],
            edit_handler=options.get("source_command", "remind"),
            edited_at=row["edited_at"],
        )
        if reply_id := options.get("confirmation_id"):
            state.primary = Reply(
                message.channel.get_partial_message(reply_id), None, 0
            )
        return state

    @commands.hybrid_group(
        name="remind", aliases=["timer", "reminder", "remindme"], usage="<when>"
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder(
        self,
        ctx: Context,
        *,
        when: Annotated[
            time.FriendlyTimeResult,
            time.UserFriendlyTime(commands.clean_content, default="…"),
        ],
    ):
        """Set a reminder for a date or after a delay.

        `fish remind 22m play Portal 2`
        `fish remind tomorrow at 3pm do the dishes`

        Times use UTC unless you've set a time zone with `fish timezone set`.
        """

        zone = await self.get_timezone(ctx.author.id)
        timer = await self.save_message_reminder(ctx, when.dt, when.arg, zone or "UTC")
        if isinstance(timer, str):
            await ctx.send(timer, allowed_mentions=discord.AllowedMentions.none())
            return
        if ctx.is_command_edit:
            msg = f"Reminder {discord.utils.format_dt(timer.expires, 'R')}: {when.arg}"
            sent = await ctx.send(msg, allowed_mentions=discord.AllowedMentions.none())
            await self.record_reminder_reply(ctx, sent.id)
            return
        delta = time.human_timedelta(when.dt, source=timer.created_at)
        msg = f"Alright {ctx.author.mention}, in {delta}: {when.arg}"
        sent = await ctx.send(msg)
        await self.record_reminder_reply(ctx, sent.id)

    @reminder.app_command.command(name="set")
    @app_commands.describe(
        when="When to remind you, e.g. 22m or tomorrow at 3pm.", text="Reminder text."
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_set(
        self,
        interaction: discord.Interaction,
        when: app_commands.Transform[datetime.datetime, time.TimeTransformer],
        text: str = "…",
    ):
        """Set a reminder for a date or after a delay."""

        # A user-installed app can receive a slash command in a private/group
        # DM where Fishie is not a participant.  The interaction response can
        # be acknowledged, but its follow-up webhook cannot post there.  Route
        # both the acknowledgement and eventual reminder to the author's DM in
        # that case.
        route_to_dm = self._interaction_requires_author_dm(interaction)
        author_dm: Optional[discord.DMChannel] = None
        response_deferred = False
        if route_to_dm:
            author_dm, response_deferred = await _prepare_reminder_dm(self, interaction)

        zone = await self.get_timezone(interaction.user.id)
        timer = await self.create_timer(
            when,
            "reminder",
            interaction.user.id,
            author_dm.id if author_dm is not None else (interaction.channel_id or 0),
            text,
            created=interaction.created_at,
            message_id=None,
            timezone=zone or "UTC",
        )
        delta = time.human_timedelta(when, source=timer.created_at)
        response = f"Alright {interaction.user.mention}, in {delta}: {text}"

        if not route_to_dm:
            await interaction.response.send_message(response)
            return

        await _respond_in_dm(self, interaction, author_dm, response_deferred, response)

    @reminder_set.error
    async def reminder_set_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, time.BadTimeTransform):
            response = str(error)
            if not self._interaction_requires_author_dm(interaction):
                await interaction.response.send_message(response, ephemeral=True)
                return

            # Transformers run before ``reminder_set`` itself, so the normal
            # callback cannot defer an interaction from a private/group DM.
            # Acknowledge it best-effort, then put the validation error in the
            # author's DM just like a successfully-created reminder.
            author_dm, deferred = await _prepare_reminder_dm(self, interaction)
            await _respond_in_dm(
                self, interaction, author_dm, deferred, response, validation=True
            )

    @reminder.command(name="delete", aliases=["remove", "cancel"], ignore_extra=False)
    @app_commands.describe(id="ID of the reminder to delete.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_delete(self, ctx: Context, *, id: int):
        """Delete one of your reminders. Find its ID with `fish remind list`."""

        query = """DELETE FROM reminders
                   WHERE id=$1
                   AND event = 'reminder'
                   AND extra #>> '{args,0}' = $2;
                """

        status = await ctx.bot.pool.execute(query, id, str(ctx.author.id))
        if status == "DELETE 0":
            return await ctx.send("No reminder found with that ID.")

        # if the current timer is being deleted
        if self._current_timer and self._current_timer.id == id:
            self._have_data.set()

        await ctx.send("Reminder deleted.", ephemeral=True)

    @reminder.command(name="clear", ignore_extra=False)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_clear(self, ctx: Context):
        """Delete all your reminders."""

        # For UX purposes this has to be two queries.

        query = """SELECT COUNT(*)
                   FROM reminders
                   WHERE event = 'reminder'
                   AND extra #>> '{args,0}' = $1;
        """

        author_id = str(ctx.author.id)
        total = int(await ctx.bot.pool.fetchval(query, author_id) or 0)
        if total == 0:
            return await ctx.send("You have no reminders.")

        confirm = await ctx.prompt(
            f"Delete {formats.plural(total):reminder}?"
        )
        if not confirm:
            return await ctx.send("Cancelled.", ephemeral=True)

        query = """DELETE FROM reminders WHERE event = 'reminder' AND extra #>> '{args,0}' = $1;"""
        await ctx.bot.pool.execute(query, author_id)

        # Check if the current timer is the one being cleared and cancel it if so
        if self._current_timer and self._current_timer.author_id == ctx.author.id:
            self._have_data.set()

        await ctx.send(
            f"Deleted {formats.plural(total):reminder}.",
            ephemeral=True,  # type: ignore
        )

    async def reminders_command(self, ctx: Context):
        query = """SELECT id, expires, extra #>> '{args,2}', extra ? 'delivery_failed'
                   FROM reminders
                   WHERE event = 'reminder'
                   AND extra #>> '{args,0}' = $1
                   ORDER BY expires
                   LIMIT 10;
                """

        records = await ctx.bot.pool.fetch(query, str(ctx.author.id))

        if len(records) == 0:
            return await ctx.send("You have no reminders.")

        entries = [
            (
                f"{_id}: {'Delivery failed' if failed else discord.utils.format_dt(expires, 'R')}",
                textwrap.shorten(message, width=512),
            )
            for _id, expires, message, failed in records
        ]

        p = FieldPageSource(entries, per_page=10)
        p.embed.title = f"Reminders for {ctx.author}"
        menu = Pager(p, ctx=ctx)
        await menu.start(ctx)

    @reminder.command(name="list", ignore_extra=False)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def reminder_list(self, ctx: Context):
        """Show up to 10 reminders, soonest first."""
        await self.reminders_command(ctx)

    @commands.command(name="reminders")
    async def reminders(self, ctx: Context):
        """Show up to 10 reminders, soonest first."""
        await self.reminders_command(ctx)

    async def _resolve_timezone_query(
        self, ctx: Context, query: str
    ) -> tuple[discord.User | discord.Member | None, TimeZone | None]:
        """Resolve a base ``timezone`` argument as a user or a location.

        Locations are resolved first so names such as ``Bulgaria`` and
        ``New York`` remain useful even when a server happens to have a member
        with a similar name.  Explicit mentions and numeric IDs are always
        treated as users.
        """

        query = query.strip()
        if not query:
            raise commands.BadArgument("Please provide a user or timezone.")

        is_user_reference = bool(re.fullmatch(r"<@!?\d+>|\d+", query))
        if not is_user_reference:
            matches = self.resolve_timezones(query)
            if matches:
                timezone = (
                    matches[0]
                    if len(matches) == 1
                    else await choose_timezone(ctx, matches)
                )
                return None, timezone

        try:
            user = await commands.UserConverter().convert(ctx, query)
        except commands.BadArgument as user_error:
            if is_user_reference:
                raise commands.BadArgument(
                    f"Could not find user {query!r}."
                ) from user_error
            raise commands.BadArgument(
                f"Could not find a user or timezone for {query!r}."
            ) from user_error
        return user, None

    async def _send_timezone_info(self, ctx: Context, tz: TimeZone) -> None:
        """Send the current time and UTC offset for a resolved timezone."""

        embed = discord.Embed(title=tz.key, colour=discord.Colour.blurple())
        dt = discord.utils.utcnow().astimezone(
            dateutil.tz.gettz(tz.key) or datetime.timezone.utc
        )
        current_time = dt.strftime("%Y-%m-%d %I:%M %p")
        embed.add_field(name="Current Time", value=current_time)

        offset = dt.utcoffset()
        if offset is not None:
            minutes, _ = divmod(int(offset.total_seconds()), 60)
            hours, minutes = divmod(minutes, 60)
            embed.add_field(name="UTC Offset", value=f"{hours:+03d}:{minutes:02d}")

        await ctx.send(embed=embed)

    @staticmethod
    def _missing_timezone(ctx: Context, user: discord.User | discord.Member) -> str:
        if user.id != ctx.author.id:
            return f"{user} hasn't set a time zone."
        command = "/settings timezone set" if ctx.interaction else "fish timezone set"
        return f"Set your time zone with `{command}`."

    async def _send_user_timezone(
        self, ctx: Context, user: discord.User | discord.Member
    ) -> None:
        """Send the current local time for a user's saved timezone."""

        tz = await self.get_timezone(user.id)
        if tz is None:
            await ctx.send(
                self._missing_timezone(ctx, user),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        current_time = discord.utils.utcnow().astimezone(
            dateutil.tz.gettz(tz) or datetime.timezone.utc
        )
        formatted = current_time.strftime("%Y-%m-%d %I:%M %p")
        await ctx.send(
            f"The current time for {user} is {formatted} ({tz}).",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @cast(Any, commands.hybrid_group)(
        name="timezone",
        aliases=("time",),
        invoke_without_command=True,
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        query="A user, timezone, UTC offset, city, state, or country."
    )
    async def timezone(self, ctx: Context, *, query: str | None = None):
        """Show the local time for a person or place."""

        if not query:
            await self._send_user_timezone(ctx, ctx.author)
            return

        user, tz = await self._resolve_timezone_query(ctx, query)
        if user is not None:
            await self._send_user_timezone(ctx, user)
        elif tz is not None:
            await self._send_timezone_info(ctx, tz)

    @timezone.command(name="set")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(tz="A timezone, UTC offset, city, state, or country.")
    async def timezone_set(self, ctx: Context, *, tz: TimeZone):
        """Set your time zone."""

        await self.save_timezone(ctx.author.id, tz.key)
        await ctx.send(
            f"Time zone set to {tz.key}.",
            ephemeral=True,
            delete_after=10,
        )

    @timezone.command(name="info")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(tz="A timezone, UTC offset, city, state, or country.")
    async def timezone_info(self, ctx: Context, *, tz: TimeZone):
        """Show the local time and UTC offset."""

        await self._send_timezone_info(ctx, tz)

    @timezone.autocomplete("query")
    @timezone_set.autocomplete("tz")
    @timezone_info.autocomplete("tz")
    async def timezone_set_autocomplete(
        self, _, argument: str
    ) -> list[app_commands.Choice[str]]:
        if not argument:
            return self._default_timezones
        matches = self.find_timezones(argument)
        return [tz.to_choice() for tz in matches[:25]]

    @timezone.command(name="get")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        user="Whose local time to show. Defaults to you."
    )
    async def timezone_get(self, ctx: Context, *, user: discord.User = commands.Author):
        """Show a user's local time."""
        self_query = user.id == ctx.author.id
        tz = await self.get_timezone(user.id)
        if tz is None:
            return await ctx.send(
                self._missing_timezone(ctx, user),
                allowed_mentions=discord.AllowedMentions.none(),
            )

        time = (
            discord.utils.utcnow()
            .astimezone(dateutil.tz.gettz(tz))
            .strftime("%Y-%m-%d %I:%M %p")
        )
        if self_query:
            msg = await ctx.send(
                f"Your timezone is {tz!r}. The current time is {time}."
            )
            await asyncio.sleep(5)
            await msg.edit(content=f"Your current time is {time}.")
        else:
            await ctx.send(f"The current time for {user} is {time}.")

    @timezone.command(name="clear")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def timezone_clear(self, ctx: Context):
        """Clear your time zone."""
        await ctx.bot.pool.execute(
            "UPDATE user_settings SET timezone = DEFAULT WHERE user_id=$1",
            ctx.author.id,
        )
        self._timezone_cache.pop(ctx.author.id, None)
        await ctx.send("Time zone cleared.", ephemeral=True)

    async def _deliver_reminder(self, timer: Timer) -> bool:
        author_id, channel_id, message = timer.args

        msg = f"<@{author_id}>, reminder from {timer.human_delta}: {message}"
        # Discord deduplicates recent sends with the same nonce if a process
        # exits between sending a message and acknowledging its database row.
        nonce = f"reminder-{timer.id}"
        mentions = discord.AllowedMentions(
            users=[discord.Object(id=author_id)],
            roles=False,
            everyone=False,
            replied_user=False,
        )

        # Prefer the original channel so text reminders can reply to the
        # message that created them.  A slash command invoked in a DM that
        # does not include Fishie stores the author's DM as its destination;
        # older timers may still contain the inaccessible source channel, so
        # gracefully fall back to the author's DM whenever resolution or
        # delivery fails.
        channel: discord.abc.Messageable | None = None
        try:
            candidate = self.bot.get_channel(channel_id)
            if candidate is None:
                candidate = await self.bot.fetch_channel(channel_id)
            if isinstance(candidate, discord.abc.Messageable):
                channel = candidate
        except discord.HTTPException:
            channel = None

        message_id = timer.kwargs.get("message_id")
        if channel is not None:
            try:
                if message_id:
                    try:
                        source_message = await channel.fetch_message(message_id)
                        await source_message.reply(
                            msg, nonce=nonce, allowed_mentions=mentions
                        )
                        return True
                    except discord.HTTPException:
                        pass

                await channel.send(msg, nonce=nonce, allowed_mentions=mentions)
                return True
            except (discord.HTTPException, AttributeError):
                pass

        # The bot may no longer be able to access the source DM (or the
        # original guild channel may have disappeared).  Delivering directly
        # to the author is reliable across restarts and private-channel
        # contexts.
        author_dm = await self._author_dm(author_id)
        if author_dm is None:
            return False
        try:
            await author_dm.send(msg, nonce=nonce, allowed_mentions=mentions)
            return True
        except discord.HTTPException:
            return False


async def setup(bot):
    await bot.add_cog(Reminder(bot))
