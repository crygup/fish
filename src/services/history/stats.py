"""Statistics shared by the public commands and optional integrations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

import discord

from services.privacy.visibility import PUBLIC_VOICE
from utils import get_or_fetch_user

if TYPE_CHECKING:
    import asyncpg

    from extensions.context import Context

WordGame = Literal["wordbomb", "lastletter"]
_WORD_GAMES = {
    "wordbomb": ("wordbomb_stats", "Word Bomb"),
    "lastletter": ("lastletter_stats", "LastLetter"),
}


async def record_word_game_result(
    pool: Any,
    user_id: int,
    game: WordGame,
    won: bool,
    tracking_enabled: bool,
) -> None:
    if not tracking_enabled:
        return
    table, _ = _WORD_GAMES[game]
    await pool.execute(
        f"""
        INSERT INTO {table} AS stats (user_id, wins, losses)
        VALUES ($1, $2, $3)
        ON CONFLICT (user_id) DO UPDATE SET
            wins = stats.wins + EXCLUDED.wins,
            losses = stats.losses + EXCLUDED.losses,
            updated_at = now()
        """,
        int(user_id),
        int(won),
        int(not won),
    )


async def send_word_game_stats(ctx: Context, user: discord.User, game: WordGame) -> None:
    table, label = _WORD_GAMES[game]
    visible = ctx.bot.db_cache.game_history_visible_to(user.id, ctx.author.id)
    selected = None
    if visible:
        selected = await ctx.bot.pool.fetchrow(
            f"SELECT wins, losses FROM {table} WHERE user_id = $1",
            user.id,
        )
    rows = await ctx.bot.pool.fetch(
        f"SELECT user_id, wins, losses FROM {table} "
        "ORDER BY wins DESC, losses ASC, updated_at ASC, user_id ASC LIMIT 5"
    )
    rows = [
        row
        for row in rows
        if ctx.bot.db_cache.game_history_visible_to(
            int(row["user_id"]), ctx.author.id
        )
    ]
    name = discord.utils.escape_markdown(
        discord.utils.escape_mentions(getattr(user, "name", str(user.id)))
    )
    wins = int(selected["wins"]) if selected is not None else 0
    losses = int(selected["losses"]) if selected is not None else 0
    lines = [
        f"## {label} stats for {name}",
        f"**Wins:** {wins:,} · **Losses:** {losses:,}",
        "### Most wins",
    ]
    if rows:
        for index, row in enumerate(rows, start=1):
            listed_user = await get_or_fetch_user(ctx.bot, int(row["user_id"]))
            listed_name = getattr(listed_user, "name", None) or str(row["user_id"])
            safe_name = discord.utils.escape_markdown(
                discord.utils.escape_mentions(listed_name)
            )
            lines.append(
                f"**#{index} {safe_name}** · "
                f"{int(row['wins']):,} wins · {int(row['losses']):,} losses"
            )
    else:
        lines.append(f"No {label} games have been recorded yet.")
    embed = discord.Embed(
        title=f"{label} stats",
        description="\n".join(lines),
        color=ctx.bot.embedcolor,
    )
    await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


async def voice_companions(
    pool: asyncpg.Pool, user_id: int, guild_id: int, *, limit: int
) -> list[asyncpg.Record]:
    """Rank public participants with strictly overlapping call intervals."""
    return await pool.fetch(
        f"""SELECT b.user_id,
                   sum(least(coalesce(a.left_at,now()), coalesce(b.left_at,now()))
                       - greatest(a.joined_at,b.joined_at)) AS shared
            FROM voice_sessions a JOIN voice_sessions b
              ON b.guild_id=a.guild_id AND b.channel_id=a.channel_id
             AND b.user_id<>a.user_id
             AND b.joined_at < coalesce(a.left_at,now())
             AND coalesce(b.left_at,now()) > a.joined_at
            LEFT JOIN user_settings u ON u.user_id=b.user_id
            LEFT JOIN opted_out o ON o.user_id=b.user_id
            WHERE a.user_id=$1 AND a.guild_id=$2
              AND {PUBLIC_VOICE}
              AND a.joined_at < coalesce(a.left_at,now())
              AND b.joined_at < coalesce(b.left_at,now())
            GROUP BY b.user_id
            ORDER BY shared DESC, b.user_id LIMIT $3""",
        user_id,
        guild_id,
        limit,
    )
