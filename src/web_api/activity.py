"""Calendar and activity summaries for Discord Tools."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Response

from extensions.logging.status_calendar import (
    fetch_calendar_rows,
    hourly_status_activity,
)
from services.privacy.visibility import PUBLIC_VOICE

from . import auth, state
from .history import _history_visible_to


def _private_response(response: Response) -> None:
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(dependencies=[Depends(_private_response)])


@router.get("/statuses/{user_id}/calendar")
async def status_calendar(
    user_id: int,
    tz: str = "UTC",
    session_id: str | None = Cookie(None, alias=state.SESSION_COOKIE),
):
    """Same 31 local days of combined activity as fish status."""
    try:
        zone = ZoneInfo(tz)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise HTTPException(400, "Invalid timezone") from None
    owner = await _history_visible_to(user_id, session_id, "status")
    now = datetime.now(UTC)
    start = now.astimezone(zone).date() - timedelta(days=30)
    rows = await fetch_calendar_rows(
        state._check_pool(), user_id, start, now, zone, owner=owner
    )
    days = await asyncio.to_thread(hourly_status_activity, rows, start, now, zone)
    return {
        "timezone": zone.key,
        "days": [
            {"date": start + timedelta(days=index), "hours": hours}
            for index, hours in enumerate(days)
        ],
    }


def _guild_label(guild_id: int) -> str:
    guild = state.bot_ref and state.bot_ref.get_guild(guild_id)
    return guild.name if guild else f"Server {guild_id}"


@router.get("/messages/{user_id}")
async def message_summary(
    user_id: int,
    session_id: str | None = Cookie(None, alias=state.SESSION_COOKIE),
):
    """Saved message counts are only for their author, even on a public profile."""
    await auth._require_self(user_id, session_id)
    pool = state._check_pool()
    settings = await pool.fetchrow(
        """SELECT EXISTS(SELECT FROM message_tracking WHERE user_id=$1 AND enabled) AS enabled,
                  NOT EXISTS(SELECT FROM user_settings WHERE user_id=$1 AND NOT tracking_enabled) AS tracking""",
        user_id,
    )
    rows = await pool.fetch(
        """SELECT guild_id, count(*) AS messages, count(reply_message_id) AS replies,
                  count(edited_at) AS edited,
                  sum(coalesce(jsonb_array_length(details->'attachments'), 0)) AS attachments
           FROM tracked_messages WHERE user_id=$1
           GROUP BY guild_id ORDER BY messages DESC, guild_id""",
        user_id,
    )
    return {
        **settings,
        "servers": [
            {
                **row,
                "guild_id": str(row["guild_id"]),
                "name": _guild_label(row["guild_id"]),
            }
            for row in rows
        ],
    }


# Session state timers are independent, and can overlap. Closed sessions have
# their timers settled by finish_voice_timers; open sessions run up to now().
_DURATIONS = """
    coalesce(left_at, now()) - joined_at AS duration,
    screen_share_time + greatest(now() - screen_share_since, interval '0') AS sharing,
    mute_time + greatest(now() - mute_since, interval '0') AS muted,
    deafen_time + greatest(now() - deafen_since, interval '0') AS deafened
"""
_PUBLIC_SERVER = """
    guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE NOT history_public OR NOT tracking_enabled)
    AND guild_id NOT IN (SELECT guild_id FROM guild_opted_out WHERE 'voice'=ANY(items))
"""


def _durations(row) -> dict[str, int]:
    return {
        key: int(row[key].total_seconds()) if row[key] else 0
        for key in ("duration", "sharing", "muted", "deafened")
    }


@router.get("/voice/{user_id}")
async def voice_summary(
    user_id: int,
    session_id: str | None = Cookie(None, alias=state.SESSION_COOKIE),
):
    owner = await _history_visible_to(user_id, session_id, "voice")
    async with (
        state._check_pool().acquire() as db,
        db.transaction(isolation="repeatable_read", readonly=True),
    ):
        if owner:
            tracking = await db.fetchval(
                """SELECT NOT EXISTS(SELECT FROM user_settings WHERE user_id=$1 AND NOT tracking_enabled)
                      AND NOT EXISTS(SELECT FROM opted_out WHERE user_id=$1 AND 'voice'=ANY(items))""",
                user_id,
            )
        totals = await db.fetch(
            f"""WITH sessions AS (
                    SELECT guild_id, {_DURATIONS}
                    FROM voice_sessions
                    WHERE user_id=$1 AND ($2 OR ({_PUBLIC_SERVER}))
                )
                SELECT guild_id, count(*) AS sessions, sum(duration) AS duration,
                       sum(sharing) AS sharing, sum(muted) AS muted, sum(deafened) AS deafened
                FROM sessions GROUP BY GROUPING SETS ((), (guild_id))
                ORDER BY duration DESC, guild_id""",
            user_id,
            owner,
        )
        # Match the bot's shared-time rules. Never return private companions
        # or identify other members through a private server, even to the owner.
        companions = await db.fetch(
            f"""WITH mine AS (
                    SELECT guild_id, channel_id, joined_at, coalesce(left_at,now()) AS ended
                    FROM voice_sessions
                    WHERE user_id=$1 AND {_PUBLIC_SERVER}
                ), shared AS (
                    SELECT a.guild_id, b.user_id,
                           sum(least(a.ended,coalesce(b.left_at,now())) -
                               greatest(a.joined_at,b.joined_at)) AS duration
                    FROM mine a JOIN voice_sessions b USING (guild_id,channel_id)
                    LEFT JOIN user_settings u ON u.user_id=b.user_id
                    LEFT JOIN opted_out o ON o.user_id=b.user_id
                    WHERE b.user_id<>$1 AND b.joined_at<a.ended
                      AND coalesce(b.left_at,now())>a.joined_at
                      AND a.ended>a.joined_at AND coalesce(b.left_at,now())>b.joined_at
                      AND {PUBLIC_VOICE}
                    GROUP BY GROUPING SETS ((a.guild_id,b.user_id), (b.user_id))
                )
                SELECT * FROM (
                    SELECT *, row_number() OVER (PARTITION BY guild_id ORDER BY duration DESC, user_id) AS rank
                    FROM shared
                ) ranked WHERE rank <= 10 ORDER BY rank""",
            user_id,
        )
    scopes = {
        row["guild_id"]: {**_durations(row), "sessions": row["sessions"], "people": []}
        for row in totals
    }
    for row in companions:
        member = state.bot_ref and state.bot_ref.get_user(row["user_id"])
        scopes[row["guild_id"]]["people"].append(
            {
                "id": str(row["user_id"]),
                "name": member.display_name if member else f"User {row['user_id']}",
                "duration": int(row["duration"].total_seconds()),
            }
        )
    result = {
        "total": scopes.pop(None),
        "servers": [
            {**stats, "guild_id": str(gid), "name": _guild_label(gid)}
            for gid, stats in scopes.items()
        ],
    }
    if owner:
        result["tracking"] = tracking
    return result


@router.get("/voice/{user_id}/sessions")
async def voice_sessions(
    user_id: int,
    guild_id: int | None = None,
    page: int = Query(1, ge=1, le=1_000_000),
    session_id: str | None = Cookie(None, alias=state.SESSION_COOKIE),
):
    """Only the account owner can see exact call dates and times."""
    await auth._require_self(user_id, session_id)
    size = 10
    rows = await state._check_pool().fetch(
        f"""SELECT guild_id, joined_at, left_at, {_DURATIONS}
            FROM voice_sessions
            WHERE user_id=$1 AND ($2::bigint IS NULL OR guild_id=$2)
            ORDER BY joined_at DESC, id DESC LIMIT $3 OFFSET $4""",
        user_id,
        guild_id,
        size + 1,
        (page - 1) * size,
    )
    return {
        "more": len(rows) > size,
        "items": [
            {
                **_durations(row),
                "name": _guild_label(row["guild_id"]),
                "joined_at": row["joined_at"],
                "left_at": row["left_at"],
            }
            for row in rows[:size]
        ],
    }
