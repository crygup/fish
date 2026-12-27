"""Shared wager transitions for the solo game controllers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING

import discord

from services.economy.games import MAX_WAGER_PAYOUT
from services.economy.wallet import BalanceOverflow, InsufficientFunds, InvalidAmount

from .streak_games import GAME_MIN_BID

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context
    from services.economy.games import Wager

    from . import Fun
    from .crash import CrashGame, CrashView
    from .mines import MinesGame, MinesView
    from .streak_games import ProgressCallback, StreakGame, WageredStreakGame


async def reserve_streak(
    cog: Fun,
    ctx: Context,
    amount: object | None,
    games: Mapping[int, StreakGame],
    source: str,
    label: str,
) -> tuple[Wager | None, bool]:
    """Return (wager, stop), distinguishing a free round from an aborted start."""
    amount, stop = await cog._resolve_coin_amount(ctx, amount)
    if stop:
        return None, True
    checker: Callable[[Context], Awaitable[bool]] | None = getattr(
        cog, "_require_currency_tracking", None
    )
    if amount is not None and callable(checker) and not await checker(ctx):
        return None, True
    if ctx.author.id in games:
        await ctx.send(
            f"You already have an active {label} game.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return None, True
    if amount is None:
        return None, False
    if amount < GAME_MIN_BID:
        await ctx.send(
            f"Minimum wager: **{GAME_MIN_BID:,} Coins**.",
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return None, True
    try:
        wager = await cog.bot.currency.open_wager(
            ctx.author.id, amount, source=source, max_payout=MAX_WAGER_PAYOUT
        )
    except (InvalidAmount, BalanceOverflow, InsufficientFunds) as error:
        await ctx.send(str(error), allowed_mentions=discord.AllowedMentions.none())
        return None, True
    return wager, False


async def refund_start(bot: Fishie, wager: Wager | None, label: str) -> None:
    if wager is None:
        return
    try:
        await bot.currency.settle_wager(wager.id, wager.stake, track_stats=False)
    except Exception:
        bot.logger.exception("Failed to refund a %s wager after startup failed", label)


async def finish_streak[T: WageredStreakGame](
    bot: Fishie,
    game: StreakGame,
    games: dict[int, T],
    model: type[T],
    progress: ProgressCallback,
    label: str,
) -> None:
    if games.get(game.user_id) is not game:
        return
    if isinstance(game, model) and not game.cashed_out and game.wager_id is not None:
        try:
            await bot.currency.settle_wager(game.wager_id, 0)
        except Exception:
            bot.logger.exception("Failed to settle a lost %s wager", label)
    if games.get(game.user_id) is game:
        games.pop(game.user_id)
    await progress(game)


async def cash_out_streak(bot: Fishie, game: WageredStreakGame, label: str) -> bool:
    if game.wager_id is None:
        return False
    try:
        settlement = await bot.currency.settle_wager(
            game.wager_id, game.potential_payout, retry_on_failure=False
        )
    except BalanceOverflow:
        game.cash_out_error = (
            "Your wallet is too close to the Coin limit to hold this payout."
        )
        return False
    except Exception:
        bot.logger.exception("Failed to cash out a %s wager", label)
        return False
    if not settlement.settled or settlement.wager.status != "cashed_out":
        game.cash_out_error = "That wager has already ended and cannot be cashed out."
        return False
    game.potential_payout = settlement.wager.payout
    return True


async def settle_solo(
    bot: Fishie,
    game: MinesGame | CrashGame,
    payout: int,
    label: str,
    *,
    track_stats: bool = True,
) -> None:
    try:
        settlement = await bot.currency.settle_wager(
            game.wager_id, payout, track_stats=track_stats
        )
        game.settled = settlement.settled
        game.settlement_error = not settlement.settled
        game.payout = settlement.wager.payout if settlement.settled else 0
    except Exception:
        game.settlement_error = True
        game.payout = 0
        bot.logger.exception("Failed to settle %s wager", label)


async def timeout_wager(view: MinesView | CrashView) -> None:
    async with view.game.lock:
        if view.game.finished:
            return
        view.game.timeout()
    view.stop()
    on_finish: Callable[..., Awaitable[None]] | None = view.on_finish
    if on_finish is not None:
        await on_finish(view.game, "timeout")
        return
    view.refresh()
    if view.message is not None:
        try:
            await view.message.edit(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException:
            pass
