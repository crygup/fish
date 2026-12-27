"""Saved history lookup preferences, independent of collection switches."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

HISTORY_CATEGORIES = {
    "avatar": "Avatars",
    "username": "Usernames",
    "display": "Display names",
    "nickname": "Nicknames",
    "discrim": "Past discriminators",
    "stag": "Server tags",
    "joins": "Server joins",
    "status": "Statuses",
    "voice": "Voice and music",
    "commands": "Command usage",
    "downloads": "Downloads",
}

# An absent settings row uses the default visibility.
# A private participant must not be identified by another person's stats.
PUBLIC_VOICE = """
    u.tracking_enabled IS NOT FALSE
    AND coalesce((u.history_visibility->>'voice')::boolean, u.history_public, true)
    AND NOT coalesce('voice'=ANY(o.items), false)
"""


def privacy_lock(bot: Any) -> asyncio.Lock:
    """Serialize committed policy updates with the full cache swap on restore."""
    return vars(bot).setdefault("_privacy_cache_lock", asyncio.Lock())


# Notifications are local to a database. Distinguish processes even when
# containers have identical PIDs.
SETTINGS_ORIGIN = uuid4().hex


@asynccontextmanager
async def settings_transaction(bot: Any, scope: str, subject: int):
    """Notify other instances only when the policy change actually commits."""
    async with bot.pool.acquire() as conn, conn.transaction():
        yield conn
        await conn.execute(
            "SELECT pg_notify('fishie_privacy', $1)",
            json.dumps({"scope": scope, "id": subject, "settings": SETTINGS_ORIGIN}),
        )


async def user_preferences(db: Any, user_id: int) -> dict[str, Any]:
    """Read all collection and visibility switches in one database snapshot."""
    row = await db.fetchrow(
        """SELECT coalesce(u.tracking_enabled, true) AS tracking_enabled,
                  coalesce(u.history_public, true) AS history_public,
                  coalesce(u.game_history_public, true) AS game_history_public,
                  coalesce(u.game_tracking_enabled, true) AS game_tracking_enabled,
                  coalesce(u.currency_tracking_enabled, true) AS currency_tracking_enabled,
                  u.history_visibility::text, o.items, r.enabled IS TRUE AS reactions,
                  m.enabled IS TRUE AS message_tracking, m.include_history
           FROM (VALUES ($1::bigint)) AS id(user_id)
           LEFT JOIN user_settings u USING(user_id)
           LEFT JOIN opted_out o USING(user_id)
           LEFT JOIN reaction_tracking r USING(user_id)
           LEFT JOIN message_tracking m USING(user_id)""",
        user_id,
    )
    saved = dict(row)
    saved["history_visibility"] = json.loads(row["history_visibility"] or "{}")
    items: set[str] = set(row["items"] or ())
    items.difference_update({"games", "currency", "reactions"})
    for key, column in (
        ("games", "game_tracking_enabled"),
        ("currency", "currency_tracking_enabled"),
        ("reactions", "reactions"),
    ):
        if not saved[column]:
            items.add(key)
    saved["items"] = sorted(items)
    return saved


def publish_preferences(bot: Any, user_id: int, saved: dict[str, Any]) -> None:
    cache = bot.db_cache
    ordinary = sorted(set(saved["items"]) - {"games", "currency", "reactions"})
    if ordinary:
        cache.opted_out[user_id] = ordinary
    else:
        cache.opted_out.pop(user_id, None)
    cache.set_tracking_enabled(user_id, saved["tracking_enabled"])
    cache.set_history_public(
        user_id, saved["history_public"], saved["history_visibility"]
    )
    cache.set_game_history_public(user_id, saved["game_history_public"])
    cache.set_game_tracking_enabled(user_id, saved["game_tracking_enabled"])
    cache.set_currency_tracking_enabled(user_id, saved["currency_tracking_enabled"])
    if saved["reactions"]:
        cache.enable_reaction_tracking(user_id)
    else:
        cache.disable_reaction_tracking(user_id)
    if saved["message_tracking"]:
        cache.message_tracking_users[user_id] = saved["include_history"]
    else:
        cache.message_tracking_users.pop(user_id, None)


async def save_privacy(
    bot: Any,
    user_id: int,
    *,
    tracking_enabled: bool | None = None,
    history_public: bool | None = None,
    game_history_public: bool | None = None,
    history_visibility: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Patch only the requested switches, including from an older open panel."""
    changes = history_visibility or {}
    if any(
        k not in HISTORY_CATEGORIES or type(v) is not bool for k, v in changes.items()
    ):
        raise ValueError("Invalid history visibility setting")
    async with privacy_lock(bot):
        # Making everything private also closes any public exceptions. A category
        # explicitly hidden by its owner stays hidden when the default is public.
        async with settings_transaction(bot, "user", user_id) as conn:
            await conn.execute(
                """
                INSERT INTO user_settings AS s
                    (user_id, tracking_enabled, history_public, game_history_public, history_visibility)
                VALUES ($1, coalesce($2,true), coalesce($3,true), coalesce($4,true), $5::text::jsonb)
                ON CONFLICT (user_id) DO UPDATE SET
                    tracking_enabled=coalesce($2,s.tracking_enabled),
                    history_public=coalesce($3,s.history_public),
                    game_history_public=coalesce($4,s.game_history_public),
                    history_visibility=(CASE WHEN $3 IS FALSE THEN coalesce(
                        (SELECT jsonb_object_agg(key,value) FROM jsonb_each(s.history_visibility)
                         WHERE value='false'::jsonb), '{}'::jsonb)
                        ELSE s.history_visibility END) || excluded.history_visibility
                """,
                user_id,
                tracking_enabled,
                history_public,
                game_history_public,
                json.dumps(changes),
            )
            saved = await user_preferences(conn, user_id)
        publish_preferences(bot, user_id, saved)
        if tracking_enabled is True:
            bot.dispatch("voice_tracking_enabled", user_id, None)
        return saved
