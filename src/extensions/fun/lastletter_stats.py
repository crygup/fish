"""Persistence helpers for LastLetter results."""

from __future__ import annotations

from typing import Any

from services.economy.currency import award_daily_capped_coins
from services.history.stats import record_word_game_result

LASTLETTER_DAILY_REWARD_CAP = 5_000


async def record_lastletter_result(
    pool: Any,
    user_id: int,
    *,
    won: bool,
    tracking_enabled: bool = True,
) -> None:
    """Record one LastLetter result when game-history tracking is enabled."""

    await record_word_game_result(pool, user_id, "lastletter", won, tracking_enabled)


async def award_lastletter_winner_coins(pool: Any, user_id: int, amount: int) -> int:
    """Award LastLetter winnings subject to the game's daily reward cap.

    LastLetter has no wager, so its reward must be bounded independently of
    the number of lobbies a user starts.  The currency service performs the
    check and credit atomically, including across multiple bot instances.
    """

    return await award_daily_capped_coins(
        pool,
        int(user_id),
        int(amount),
        LASTLETTER_DAILY_REWARD_CAP,
        "lastletter",
    )
