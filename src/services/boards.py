"""Shared board configuration for settings and reaction events."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.cache import DEFAULT_BOARD_EMOJIS, BoardConfig

if TYPE_CHECKING:
    import discord

    from core import Fishie


async def refresh_board(
    bot: Fishie, guild_id: int, board_type: str
) -> BoardConfig | None:
    row = await bot.pool.fetchrow(
        """
        SELECT guild_id, board_type, channel_id, enabled, threshold, allow_nsfw,
               emoji_name, emoji_id, emoji_animated, emoji_set_by
        FROM guild_boards
        WHERE guild_id = $1 AND board_type = $2
        """,
        guild_id,
        board_type,
    )
    if row is None:
        bot.db_cache.remove_board(guild_id, board_type)
        return None
    return bot.db_cache.set_board(**dict(row))


async def repair_board_emoji(
    bot: Fishie, guild: discord.Guild, config: BoardConfig
) -> BoardConfig | None:
    if config.emoji_id is None or guild.get_emoji(config.emoji_id) is not None:
        return config

    kind = config.board_type
    # Match the deleted ID too: a moderator could have picked a new emoji.
    if bot.db_cache.board_default_emoji_is_available(guild.id, kind):
        await bot.pool.execute(
            """
            UPDATE guild_boards
            SET emoji_name = $4, emoji_id = NULL, emoji_animated = FALSE,
                emoji_set_by = NULL, updated_at = NOW()
            WHERE guild_id = $1 AND board_type = $2 AND emoji_id = $3
            """,
            guild.id,
            kind,
            config.emoji_id,
            DEFAULT_BOARD_EMOJIS[kind],
        )
    elif not config.enabled:
        return config
    else:
        status = await bot.pool.execute(
            """
            UPDATE guild_boards SET enabled = FALSE, updated_at = NOW()
            WHERE guild_id = $1 AND board_type = $2 AND emoji_id = $3 AND enabled
            """,
            guild.id,
            kind,
            config.emoji_id,
        )
        if status == "UPDATE 1":
            bot.logger.warning(
                "Disabled %s in guild %s: the other board uses its fallback emoji",
                kind,
                guild.id,
            )
    return await refresh_board(bot, guild.id, kind)
