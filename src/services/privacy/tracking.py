"""Shared, transactional tracking switches for Discord and the dashboard."""

from __future__ import annotations

from typing import Any

from core.cache import guild_category

from .visibility import (
    privacy_lock,
    publish_preferences,
    settings_transaction,
    user_preferences,
)


def _patch(items: set[str], changes: dict[str, bool]) -> list[str]:
    for key, enabled in changes.items():
        if enabled:
            items.discard(key)
        else:
            items.add(key)
    return sorted(items)


def _cache_items(bot: Any, subject: int, items: list[str]) -> None:
    if items:
        bot.db_cache.opted_out[subject] = items
    else:
        bot.db_cache.opted_out.pop(subject, None)


async def guild_preferences(db: Any, guild_id: int) -> dict[str, Any]:
    row = await db.fetchrow(
        """SELECT coalesce(g.tracking_enabled, true) AS tracking_enabled,
                  coalesce(g.history_public, true) AS history_public, o.items
           FROM (VALUES ($1::bigint)) AS id(guild_id)
           LEFT JOIN guild_settings g USING(guild_id)
           LEFT JOIN guild_opted_out o USING(guild_id)""",
        guild_id,
    )
    return {**row, "items": sorted({guild_category(k) for k in row["items"] or ()})}


async def refresh_settings(bot: Any, scope: str, subject: int) -> None:
    """Reload a peer's change from one snapshot while holding privacy_lock."""
    cache = bot.db_cache
    if scope == "guild":
        row = await guild_preferences(bot.pool, subject)
        had_voice = cache.guild_tracking_enabled(subject, "voice")
        _cache_items(bot, subject, row["items"])
        cache.set_guild_tracking_enabled(subject, row["tracking_enabled"])
        cache.set_guild_history_public(subject, row["history_public"])
        if not had_voice and cache.guild_tracking_enabled(subject, "voice"):
            bot.dispatch("voice_tracking_enabled", None, subject)
        return

    paused = cache.user_tracking_opted_out(subject, "voice")
    publish_preferences(bot, subject, await user_preferences(bot.pool, subject))
    if paused and not cache.user_tracking_opted_out(subject, "voice"):
        bot.dispatch("voice_tracking_enabled", subject, None)


async def save_user_tracking(
    bot: Any, user_id: int, changes: dict[str, bool], *, all_enabled: bool | None = None
) -> dict[str, Any]:
    """Apply only the clicked switches, not the snapshot held by an open panel."""
    async with privacy_lock(bot):
        async with settings_transaction(bot, "user", user_id) as conn:
            await conn.execute(
                "INSERT INTO user_settings(user_id) VALUES ($1) ON CONFLICT DO NOTHING",
                user_id,
            )
            # Lock the same row for both interfaces, even on the first edit.
            await conn.fetchval(
                "SELECT user_id FROM user_settings WHERE user_id=$1 FOR UPDATE", user_id
            )
            categories = {
                k: v
                for k, v in changes.items()
                if k not in {"games", "currency", "reactions", "messages"}
            }
            if categories:
                stored = await conn.fetchval(
                    "SELECT items FROM opted_out WHERE user_id=$1", user_id
                )
                ordinary = _patch(set(stored or ()), categories)
                await conn.execute(
                    """INSERT INTO opted_out(user_id,items) VALUES ($1,$2)
                       ON CONFLICT(user_id) DO UPDATE SET items=excluded.items""",
                    user_id,
                    ordinary,
                )
            if all_enabled is not None or "games" in changes or "currency" in changes:
                await conn.execute(
                    """UPDATE user_settings SET tracking_enabled=coalesce($2,tracking_enabled),
                       game_tracking_enabled=coalesce($3,game_tracking_enabled),
                       currency_tracking_enabled=coalesce($4,currency_tracking_enabled) WHERE user_id=$1""",
                    user_id,
                    all_enabled,
                    changes.get("games"),
                    changes.get("currency"),
                )
            # Disabling everything revokes both opt-ins. Enabling everything never grants them.
            if all_enabled is False:
                await conn.execute(
                    """UPDATE message_tracking SET enabled=false, include_history=false,
                       updated_at=now() WHERE user_id=$1 AND enabled""",
                    user_id,
                )
            if all_enabled is False or "reactions" in changes:
                reactions = all_enabled is not False and changes["reactions"]
                await conn.execute(
                    """INSERT INTO reaction_tracking(user_id,enabled) VALUES($1,$2)
                       ON CONFLICT(user_id) DO UPDATE SET enabled=excluded.enabled, updated_at=now()""",
                    user_id,
                    reactions,
                )

            saved = await user_preferences(conn, user_id)
        publish_preferences(bot, user_id, saved)
        if saved["tracking_enabled"] and changes.get("voice"):
            bot.dispatch("voice_tracking_enabled", user_id, None)
        return saved


async def save_guild_tracking(
    bot: Any,
    guild_id: int,
    changes: dict[str, bool],
    *,
    tracking_enabled: bool | None = None,
    history_public: bool | None = None,
) -> dict[str, Any]:
    async with privacy_lock(bot):
        async with settings_transaction(bot, "guild", guild_id) as conn:
            await conn.execute(
                "INSERT INTO guild_settings(guild_id) VALUES ($1) ON CONFLICT DO NOTHING",
                guild_id,
            )
            row = await conn.fetchrow(
                "SELECT tracking_enabled, history_public FROM guild_settings WHERE guild_id=$1 FOR UPDATE",
                guild_id,
            )
            stored = await conn.fetchval(
                "SELECT items FROM guild_opted_out WHERE guild_id=$1", guild_id
            )
            items = _patch({guild_category(k) for k in stored or ()}, changes)
            if changes:
                await conn.execute(
                    """INSERT INTO guild_opted_out(guild_id,items) VALUES ($1,$2)
                       ON CONFLICT(guild_id) DO UPDATE SET items=excluded.items""",
                    guild_id,
                    items,
                )
            tracking = (
                row["tracking_enabled"]
                if tracking_enabled is None
                else tracking_enabled
            )
            public = row["history_public"] if history_public is None else history_public
            if tracking_enabled is not None or history_public is not None:
                await conn.execute(
                    "UPDATE guild_settings SET tracking_enabled=$2, history_public=$3 WHERE guild_id=$1",
                    guild_id,
                    tracking,
                    public,
                )
        _cache_items(bot, guild_id, items)
        bot.db_cache.set_guild_tracking_enabled(guild_id, tracking)
        bot.db_cache.set_guild_history_public(guild_id, public)
        if (
            tracking
            and "voice" not in items
            and (changes.get("voice") or tracking_enabled)
        ):
            bot.dispatch("voice_tracking_enabled", None, guild_id)
        return {"items": items, "tracking_enabled": tracking, "history_public": public}
