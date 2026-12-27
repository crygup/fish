"""Public interface for the Coins economy. All feature services share one wallet."""

from __future__ import annotations

from typing import Any

from .games import Games
from .inventory import Inventory
from .rewards import Rewards


class CurrencyService(Games, Inventory, Rewards):
    """Single service shared by commands, background workers and the dashboard."""


async def award_daily_capped_coins(
    pool: Any,
    user_id: int,
    amount: int,
    daily_cap: int,
    source: str,
) -> int:
    """Game-friendly wrapper for an atomic, UTC-day-capped reward."""

    return await CurrencyService(pool).award_daily_capped(
        user_id, amount, daily_cap, source
    )
