"""Shared, consent-checked writer for live guild messages and channel imports."""

from __future__ import annotations

import json
from datetime import datetime
from typing import TYPE_CHECKING

import discord

from core.cog import is_operational_guild
from services.privacy.deletions import PRIVACY_LOCK
from services.privacy.visibility import privacy_lock, settings_transaction
from utils.network import canonical_media_url, refresh_discord_attachment_url

if TYPE_CHECKING:
    from core.bot import Fishie


async def set_message_tracking(bot: Fishie, user_id: int, *, enabled: bool) -> bool:
    async with privacy_lock(bot):
        async with settings_transaction(bot, "user", user_id) as conn:
            await conn.execute(
                "INSERT INTO user_settings(user_id) VALUES ($1) ON CONFLICT DO NOTHING",
                user_id,
            )
            tracking = await conn.fetchval(
                "SELECT tracking_enabled FROM user_settings WHERE user_id=$1 FOR UPDATE",
                user_id,
            )
            if enabled and tracking is False:
                return False
            # Keep both columns in sync without expanding older new-only opt-ins.
            await conn.execute(
                """INSERT INTO message_tracking(user_id, enabled, include_history)
                   VALUES ($1, $2, $2)
                   ON CONFLICT (user_id) DO UPDATE SET enabled=EXCLUDED.enabled,
                      include_history=EXCLUDED.include_history, updated_at=now()""",
                user_id,
                enabled,
            )
        bot.db_cache.set_tracking_enabled(user_id, tracking)
        if enabled:
            bot.db_cache.message_tracking_users[user_id] = True
        else:
            bot.db_cache.message_tracking_users.pop(user_id, None)
        return True


async def get_tracked_attachment_url(
    bot: Fishie, *, user_id: int, message_id: int, attachment_id: int
) -> str | None:
    """Resolve one saved upload for its author without persisting a signed URL."""
    url = await bot.pool.fetchval(
        """SELECT file->>'url' FROM tracked_messages m
           CROSS JOIN jsonb_array_elements(m.details->'attachments') AS files(file)
           WHERE m.user_id=$1 AND m.message_id=$2 AND file->>'id'=$3""",
        user_id,
        message_id,
        str(attachment_id),
    )
    return await refresh_discord_attachment_url(bot, url) if url else None


def _record(message: discord.Message) -> dict:
    # Never serialize a Discord message wholesale. Forwarded snapshots, quoted
    # content, link previews and signed attachment URLs can contain others' data.
    ref = message.reference if message.type == discord.MessageType.reply else None
    parent = (ref.resolved or ref.cached_message) if ref else None
    details = {
        "type": message.type.value,
        "flags": message.flags.value,
        "pinned": message.pinned,
        "tts": message.tts,
        "mention_everyone": message.mention_everyone,
        "user_mentions": message.raw_mentions,
        "role_mentions": message.raw_role_mentions,
        "channel_mentions": message.raw_channel_mentions,
        "stickers": [sticker.id for sticker in message.stickers],
        "embed_types": [embed.type for embed in message.embeds],
        "attachments": [
            {
                "id": item.id,
                "url": canonical_media_url(item.url),
                "filename": item.filename,
                "size": item.size,
                "type": item.content_type,
                "width": item.width,
                "height": item.height,
                "duration": item.duration,
                "description": item.description,
                "spoiler": item.is_spoiler(),
            }
            for item in message.attachments
        ],
    }
    if message.poll:
        details["poll"] = {
            "question": message.poll.question,
            "answers": [answer.text for answer in message.poll.answers],
        }
    return {
        "message_id": message.id,
        "user_id": message.author.id,
        "channel_id": message.channel.id,
        "created_at": message.created_at.isoformat(),
        "edited_at": message.edited_at.isoformat() if message.edited_at else None,
        "content": message.content,
        "reply_message_id": ref.message_id if ref else None,
        "reply_channel_id": ref.channel_id if ref else None,
        "receiver_id": parent.author.id
        if isinstance(parent, discord.Message)
        else None,
        "details": {key: value for key, value in details.items() if value},
    }


# Recheck the live settings for each batch, not just at the start of a long
# import. Row locks serialize with opt-outs; the shared privacy lock protects
# against racing an account or category deletion.
_SAVE = """
    INSERT INTO tracked_messages AS old
        (message_id, user_id, guild_id, channel_id, created_at, edited_at,
         content, reply_message_id, reply_channel_id, receiver_id, details)
    SELECT m.message_id, m.user_id, $1, m.channel_id, m.created_at, m.edited_at,
           m.content, m.reply_message_id, m.reply_channel_id, m.receiver_id, m.details
    FROM jsonb_populate_recordset(NULL::tracked_messages, $2::text::jsonb) m
    JOIN message_tracking t ON t.user_id=m.user_id AND t.enabled
    WHERE (CASE WHEN $3::timestamptz IS NOT NULL THEN t.include_history AND t.updated_at <= $3
                ELSE m.created_at >= t.updated_at OR (m.edited_at >= t.updated_at AND EXISTS (
                    SELECT FROM tracked_messages saved WHERE saved.message_id=m.message_id
                )) END)
      AND NOT EXISTS (SELECT FROM user_settings WHERE user_id=m.user_id AND NOT tracking_enabled)
      AND NOT EXISTS (SELECT FROM privacy_deleted_rows
                      WHERE table_name='tracked_messages'
                        AND identity_data->>'message_id'=m.message_id::text)
      AND NOT EXISTS (SELECT FROM guild_settings WHERE guild_id=$1 AND NOT tracking_enabled)
      AND NOT EXISTS (SELECT FROM guild_opted_out WHERE guild_id=$1 AND 'messages'=ANY(items))
    ORDER BY m.message_id
    FOR SHARE OF t
    -- Same revision: repair only missing links by attachment ID, keeping the
    -- original order. Only a newer Discord edit replaces the message body.
    ON CONFLICT (message_id) DO UPDATE
       SET content=CASE WHEN EXCLUDED.edited_at IS DISTINCT FROM old.edited_at
                        THEN EXCLUDED.content ELSE old.content END,
           edited_at=EXCLUDED.edited_at,
           details=CASE WHEN EXCLUDED.edited_at IS DISTINCT FROM old.edited_at
                        THEN EXCLUDED.details
                        ELSE jsonb_set(old.details, '{attachments}', (
                            SELECT jsonb_agg(
                                CASE WHEN src.file IS NULL THEN saved.file
                                     ELSE saved.file || jsonb_build_object('url', src.file->>'url')
                                END ORDER BY saved.pos)
                            FROM jsonb_array_elements(old.details->'attachments')
                                 WITH ORDINALITY AS saved(file, pos)
                            LEFT JOIN jsonb_array_elements(EXCLUDED.details->'attachments') src(file)
                              ON src.file->>'id'=saved.file->>'id'
                             AND coalesce(saved.file->>'url', '')=''
                             AND src.file->>'url'<>''
                        )) END,
           receiver_id=coalesce(old.receiver_id, EXCLUDED.receiver_id),
           reply_channel_id=coalesce(old.reply_channel_id, EXCLUDED.reply_channel_id),
           reply_message_id=coalesce(old.reply_message_id, EXCLUDED.reply_message_id)
     WHERE old.user_id=EXCLUDED.user_id AND old.guild_id=EXCLUDED.guild_id
       AND old.channel_id=EXCLUDED.channel_id
       AND (EXCLUDED.edited_at > coalesce(old.edited_at, old.created_at)
            OR (EXCLUDED.edited_at IS NOT DISTINCT FROM old.edited_at
                AND EXCLUDED.details ? 'attachments'
                AND EXISTS (
                    SELECT FROM jsonb_array_elements(old.details->'attachments') saved(file)
                    JOIN jsonb_array_elements(EXCLUDED.details->'attachments') src(file)
                      ON src.file->>'id'=saved.file->>'id'
                    WHERE coalesce(saved.file->>'url', '')='' AND src.file->>'url'<>''
                )))
"""


async def save_messages(
    bot: Fishie,
    guild_id: int,
    messages: list[discord.Message],
    *,
    import_started: datetime | None = None,
) -> int:
    cache = bot.db_cache
    if (
        bot.is_legacy_bot
        or is_operational_guild(guild_id)
        or not cache.guild_tracking_enabled(guild_id, "messages")
    ):
        return 0
    rows = []
    for msg in messages:
        if (
            msg.guild is None
            or msg.guild.id != guild_id
            or msg.author.bot
            or msg.webhook_id is not None
            or msg.is_system()
            or msg.flags.ephemeral
        ):
            continue
        history = cache.message_tracking_users.get(msg.author.id)
        if history is None or (import_started is not None and not history):
            continue
        if not cache.user_tracking_opted_out(msg.author.id, "messages"):
            rows.append(_record(msg))
    if not rows:
        return 0
    async with bot.pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", PRIVACY_LOCK)
        result = await conn.execute(_SAVE, guild_id, json.dumps(rows), import_started)
    return int(result.rsplit(" ", 1)[-1])
