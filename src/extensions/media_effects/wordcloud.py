"""Aggregate only visible, currently opted-in channel messages. No raw text cache."""

from __future__ import annotations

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
from utils.rich_text import text_font

_STOP = set(
    "the and that are have this you your can for was his she her they their from out how what why when where who with not its just it's i'm but all yeah has about like into more will one too are them then been there don't now our lot only get were did had some".split()
)
_SKIP = re.compile(r"https?://\S+|<[^>]+>|\S+@\S+|\b[\w-]{25,}\b", re.I)


async def frequencies(ctx: Context, options: dict[str, Any]) -> Counter[str]:
    guild = ctx.guild
    if guild is None or not isinstance(ctx.author, discord.Member):
        raise commands.NoPrivateMessage()
    channel = ctx.channel
    if not isinstance(
        channel, (discord.TextChannel, discord.Thread, discord.VoiceChannel)
    ):
        raise commands.BadArgument("Use a server channel with message history.")
    for member in (ctx.author, guild.me):
        perms = channel.permissions_for(member)
        if not (perms.view_channel and perms.read_message_history):
            raise commands.BadArgument("We both need access to this channel's history.")
    target = options.get("user", "").strip()
    uid = (await commands.MemberConverter().convert(ctx, target)).id if target else None
    # Match the live message IDs, not deleted messages or old versions of edits.
    since = discord.utils.utcnow() - timedelta(days=options["days"])
    messages = {
        m.id: m.content
        for m in [
            msg
            async for msg in channel.history(limit=500, after=since, oldest_first=False)
        ]
        if not m.author.bot and m.content and (not uid or m.author.id == uid)
    }
    rows = await ctx.bot.pool.fetch(
        """SELECT m.message_id FROM tracked_messages m
           JOIN message_tracking t ON t.user_id=m.user_id AND t.enabled
           LEFT JOIN user_settings u ON u.user_id=m.user_id
           LEFT JOIN guild_settings g ON g.guild_id=m.guild_id
           WHERE m.guild_id=$1 AND m.channel_id=$2 AND m.message_id=ANY($3::bigint[])
             AND coalesce(u.tracking_enabled,true) AND coalesce(g.tracking_enabled,true)
             AND (m.user_id=$4 OR (coalesce(u.history_public,false) AND coalesce(g.history_public,true)))
             AND NOT EXISTS (SELECT FROM guild_opted_out WHERE guild_id=$1 AND 'messages'=ANY(items))""",
        guild.id,
        channel.id,
        list(messages),
        ctx.author.id,
    )
    counts: Counter[str] = Counter()
    for row in rows:
        clean = _SKIP.sub(" ", messages[row["message_id"]][:4000]).casefold()
        counts.update(
            w for w in re.findall(r"\b[^\W\d_]{3,20}\b", clean) if w not in _STOP
        )
    if not counts:
        raise commands.BadArgument("No eligible messages in this channel.")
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
