"""Aggregate only visible, currently opted-in channel messages. No raw text cache."""

from __future__ import annotations

import asyncio
import math
import random
import re
from collections import Counter
from datetime import timedelta
from typing import Any

import discord
from discord.ext import commands
from PIL import Image, ImageDraw

from extensions.context import Context
from utils.channel_permissions import require_channel_access
from utils.rich_text import text_font

_STOP = set(
    "the and that are have this you your can for was his she her they their from out how what why when where who with not its just it's i'm but all yeah has about like into more will one too are them then been there don't now our lot only get were did had some".split()
)
_SKIP = re.compile(r"https?://\S+|<[^>]+>|\S+@\S+|\b[\w-]{25,}\b", re.I)


_CHANNEL_TYPES = (
    discord.TextChannel,
    discord.Thread,
    discord.VoiceChannel,
    discord.StageChannel,
)


def _readable(channel: Any, viewer: discord.Member, destination: Any) -> bool:
    if not isinstance(channel, _CHANNEL_TYPES):
        return False
    try:
        require_channel_access(viewer, channel, "read_message_history")
    except commands.CommandError:
        return False
    if channel.id == destination.id:
        return True
    # A publicly posted image must not reveal a different restricted channel.
    if isinstance(channel, discord.Thread) and channel.is_private():
        return False
    if channel.is_nsfw() and not destination.is_nsfw():
        return False
    public = channel.permissions_for(channel.guild.default_role)
    return public.view_channel and public.read_message_history


def _channel_ids(ctx: Context, selected: str, globally: bool) -> list[int]:
    guild = ctx.guild
    if guild is None or not isinstance(ctx.author, discord.Member):
        raise commands.NoPrivateMessage()
    if not _readable(ctx.channel, ctx.author, ctx.channel):
        raise commands.BadArgument("We both need access to this channel's history.")
    if selected and globally:
        raise commands.BadArgument("Choose specific channels or -global, not both.")
    if selected:
        ids = set()
        for token in selected.split(","):
            token = token.strip()
            if not token:
                continue
            match = re.fullmatch(r"<#(\d+)>|(\d+)", token)
            if match:
                channel = guild.get_channel_or_thread(int(match[1] or match[2]))
            else:
                name = token.removeprefix("#").casefold()
                matches = [
                    c
                    for c in (*guild.channels, *guild.threads)
                    if c.name.casefold() == name
                ]
                channel = matches[0] if len(matches) == 1 else None
            if not channel or not _readable(channel, ctx.author, ctx.channel):
                raise commands.BadArgument(
                    "Mention a readable channel in this server. For a private channel, run wordcloud there."
                )
            ids.add(channel.id)
        if not ids:
            raise commands.BadArgument("Mention a channel to include.")
        return list(ids)

    ids = {ctx.channel.id}
    for server in ctx.bot.guilds if globally else [guild]:
        viewer = (
            ctx.author if server.id == guild.id else server.get_member(ctx.author.id)
        )
        if not viewer or server.unavailable:
            continue
        ids.update(
            c.id
            for c in (*server.channels, *server.threads)
            if _readable(c, viewer, ctx.channel)
        )
    return list(ids)


def _count_words(rows: list[Any]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for row in rows:
        clean = _SKIP.sub(" ", row["content"][:4000]).casefold()
        counts.update(
            w for w in re.findall(r"\b[^\W\d_]{3,20}\b", clean) if w not in _STOP
        )
    return counts


async def frequencies(ctx: Context, options: dict[str, Any]) -> Counter[str]:
    if ctx.guild is None:
        raise commands.NoPrivateMessage()
    target = options.get("user", "").strip()
    uid = ctx.author.id
    if target and target not in {"me", str(uid), f"<@{uid}>", f"<@!{uid}>"}:
        raise commands.BadArgument("You can only make a word cloud from your own messages.")
    globally = options.get("global", False)
    channels = _channel_ids(ctx, options.get("channel", ""), globally)
    since = discord.utils.utcnow() - timedelta(days=options["days"])
    counts: Counter[str] = Counter()
    # Stream only this author's own text, never quoted messages or attachment data.
    # The snowflake bound uses tracked_messages_author_idx even across servers.
    async with ctx.bot.pool.acquire() as conn, conn.transaction(readonly=True):
        cursor = await conn.cursor(
            """SELECT m.content FROM tracked_messages m
               JOIN message_tracking t ON t.user_id=m.user_id AND t.enabled
               LEFT JOIN user_settings u ON u.user_id=m.user_id
               LEFT JOIN guild_settings g ON g.guild_id=m.guild_id
               WHERE m.user_id=$1 AND m.message_id >= $2 AND m.created_at >= $3
                 AND m.channel_id=ANY($4::bigint[]) AND ($5::bigint IS NULL OR m.guild_id=$5)
                 AND m.content <> '' AND NOT (m.details ? 'deleted')
                 AND coalesce(u.tracking_enabled,true) AND coalesce(g.tracking_enabled,true)
                 AND NOT EXISTS (SELECT FROM opted_out WHERE user_id=m.user_id AND 'messages'=ANY(items))
                 AND NOT EXISTS (SELECT FROM guild_opted_out WHERE guild_id=m.guild_id AND 'messages'=ANY(items))
               ORDER BY m.message_id DESC""",
            uid,
            discord.utils.time_snowflake(since),
            since,
            channels,
            None if globally else ctx.guild.id,
        )
        while rows := await cursor.fetch(512):
            counts.update(await asyncio.to_thread(_count_words, rows))
    if not counts:
        cache = ctx.bot.db_cache
        if not globally and not cache.guild_tracking_enabled(ctx.guild.id, "messages"):
            raise commands.BadArgument("Message tracking is off in this server.")
        if uid in cache.tracking_disabled_users:
            command = (
                "/settings privacy" if ctx.interaction else f"{ctx.clean_prefix}settings"
            )
            raise commands.BadArgument(f"Turn on tracking in `{command}` first.")
        if uid not in cache.message_tracking_users or cache.user_tracking_opted_out(
            uid, "messages"
        ):
            command = (
                "/settings messages"
                if ctx.interaction
                else f"{ctx.clean_prefix}tracking messages"
            )
            raise commands.BadArgument(f"Turn on message tracking in `{command}` first.")
        raise commands.BadArgument("No saved words for this period.")
    return counts


def draw(counts: Counter[str], limit: int, seed: int) -> Image.Image:
    image = Image.new("RGBA", (900, 500), "#181a20")
    canvas = ImageDraw.Draw(image)
    rng = random.Random(seed)
    boxes = []
    maximum = counts.most_common(1)[0][1]
    for i, (word, count) in enumerate(counts.most_common(limit)):
        size = max(15, int(86 * math.sqrt(count / maximum) / (1 + i * 0.025)))
        font = text_font(word, size)
        left_edge, top_edge, right_edge, bottom_edge = canvas.textbbox(
            (0, 0), word, font=font
        )
        w, h = right_edge - left_edge + 10, bottom_edge - top_edge + 8
        if w > 890:
            font = text_font(word, max(10, int(size * 885 / w)))
            left_edge, top_edge, right_edge, bottom_edge = canvas.textbbox(
                (0, 0), word, font=font
            )
            w, h = right_edge - left_edge + 10, bottom_edge - top_edge + 8
        for j in range(500):
            a = 2.4 * j
            rad = math.sqrt(j / 500)
            x = round(450 - w / 2 + rad * 520 * math.cos(a))
            y = round(250 - h / 2 + rad * 310 * math.sin(a))
            if x < 0 or y < 0 or x + w > 900 or y + h > 500:
                continue
            if any(
                x < right and x + w > left and y < bottom and y + h > top
                for left, top, right, bottom in boxes
            ):
                continue
            boxes.append((x, y, x + w, y + h))
            canvas.text(
                (x + 5 - left_edge, y + 4 - top_edge),
                word,
                font=font,
                fill=rng.choice(
                    ("#b2ccff", "#ffbadf", "#f4e3ba", "#a9e3da", "#d8ccff")
                ),
            )
            break
    return image
