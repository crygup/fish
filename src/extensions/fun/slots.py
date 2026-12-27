"""Weighted three-reel Slots game and its Components V2 display."""

from __future__ import annotations

import asyncio
import random
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import discord
from discord.ext import commands

from services.economy.wallet import CurrencyError

from .pvp import guard_game_start

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


SLOTS_MIN_BID = 10
# Compatibility export only.  Slots wagers are no longer capped at 10,000;
# validation uses the wallet balance and the shared minimum instead.
SLOTS_MAX_BID = 10_000
SLOTS_MAX_ROUNDS = 10
SLOTS_DEFAULT_BID = 100
SLOTS_CURSOR_DELAY = 1.0
SLOTS_REVEAL_INTERVAL = 1.5
SLOTS_SOURCE = "slots"

# The supplied percentages sum to 100.5% because the source table rounds each
# value independently.  random.choices normalises these weights, preserving
# the intended relative odds while keeping every symbol selectable.
SLOT_SYMBOLS: tuple[str, ...] = (
    "🍒",
    "🍋",
    "🍇",
    "🔔",
    "💎",
    "7️⃣",
    "🌽",
)
SLOT_WEIGHTS: tuple[float, ...] = (35.0, 25.0, 18.0, 12.0, 7.0, 3.0, 0.5)
SLOT_PAYOUTS: dict[str, tuple[float, float]] = {
    "🍒": (0.90, 3.0),
    "🍋": (1.10, 6.0),
    "🍇": (1.25, 12.0),
    "🔔": (2.0, 25.0),
    "💎": (4.0, 75.0),
    "7️⃣": (8.0, 300.0),
    "🌽": (20.0, 670.0),
}


def _payout_for(reels: tuple[str, ...], stake: int) -> tuple[int, float, str | None]:
    """Return payout, multiplier and matching symbol for a completed spin."""

    if len(reels) != 3:
        raise ValueError("Slots requires exactly three reels.")
    if reels[0] == reels[1] == reels[2]:
        multiplier = SLOT_PAYOUTS[reels[0]][1]
        return int(stake * multiplier), multiplier, reels[0]
    if reels[0] == reels[1]:
        symbol = reels[0]
    elif reels[0] == reels[2]:
        symbol = reels[0]
    elif reels[1] == reels[2]:
        symbol = reels[1]
    else:
        return 0, 0.0, None
    multiplier = SLOT_PAYOUTS[symbol][0]
    return int(stake * multiplier), multiplier, symbol


def choose_reels(rng: random.Random | Any = random) -> tuple[str, str, str]:
    """Choose one weighted symbol for each reel."""

    return cast(
        tuple[str, str, str],
        tuple(rng.choices(SLOT_SYMBOLS, weights=SLOT_WEIGHTS, k=3)),
    )


@dataclass(slots=True)
class SlotsGame:
    ctx: Context
    user_id: int
    stake: int
    wager_id: int
    reels: tuple[str, str, str] = field(default_factory=lambda: ("🟦", "🟦", "🟦"))
    revealed: list[str | None] = field(default_factory=lambda: [None, None, None])
    cursor: int = 0
    cursor_visible: bool = False
    payout: int = 0
    multiplier: float = 0.0
    matching_symbol: str | None = None
    finished: bool = False
    settled: bool = False


@dataclass(slots=True)
class SlotsSession:
    """A group of spins rendered and animated in one message."""

    ctx: Context
    user_id: int
    games: list[SlotsGame]
    message: discord.Message | None = None
    task: asyncio.Task[None] | None = field(default=None, repr=False)
    finished: bool = False

    @property
    def stake(self) -> int:
        return sum(game.stake for game in self.games)

    @property
    def payout(self) -> int:
        return sum(game.payout for game in self.games)


def slot_line(game: SlotsGame) -> str:
    """Render the fish cursor moving across the three unrevealed reels."""

    visible = [symbol or "🟦" for symbol in game.revealed]
    if game.finished:
        return "".join(visible)
    # Keep the opening board clean for a moment.  The fish cursor enters on
    # the first update, rather than appearing in front of the reels in the
    # initial message.
    if not game.cursor_visible:
        return "".join(visible)
    cursor = max(0, min(3, game.cursor))
    if cursor >= 3:
        return "".join(visible)
    # The fish occupies the current reel; it is a cursor, not a fourth reel.
    visible[cursor] = "🐟"
    return "".join(visible)


class SlotsView(discord.ui.LayoutView):
    """Components V2 display for a Slots spin."""

    def __init__(self, cog: SlotsCommands, game: SlotsGame | SlotsSession):
        super().__init__(timeout=None)
        self.cog = cog
        self.game = game
        self.games = game.games if isinstance(game, SlotsSession) else [game]
        self.display = discord.ui.TextDisplay(self._content())
        self.footer = discord.ui.TextDisplay(self._footer())
        self.container = discord.ui.Container(
            self.display,
            discord.ui.Separator(),
            self.footer,
            accent_color=getattr(cog.bot, "embedcolor", discord.Colour.blurple()),
        )
        self.add_item(self.container)

    @staticmethod
    def _result_text(game: SlotsGame) -> str:
        if not game.payout:
            return "No match · 0 Coins"
        symbol = game.matching_symbol or ""
        match = "3-match" if game.reels.count(symbol) == 3 else f"2-match {symbol}"
        return f"{match} · {game.payout:,} Coins"

    def _content(self) -> str:
        if len(self.games) == 1:
            return f"## Slots\n{slot_line(self.games[0])}"
        rows = [
            (
                f"{slot_line(game)} · {self._result_text(game)}"
                if game.finished
                else slot_line(game)
            )
            for game in self.games
        ]
        return "## Slots\n" + "\n".join(rows)

    def _footer(self) -> str:
        if len(self.games) != 1:
            return (
                f"-# Total spent: **{self.game.stake:,} Coins** · "
                f"Total payout: **{self.game.payout:,} Coins**"
            )
        game = self.games[0]
        if not game.finished:
            return f"-# Wager: **{game.stake:,} Coins**"
        if game.payout:
            symbol = game.matching_symbol or ""
            match = "3-match" if game.reels.count(symbol) == 3 else "2-match"
            return (
                f"-# {match} {symbol} · **{game.multiplier:g}×** · "
                f"Payout: **{game.payout:,} Coins**"
            )
        return "-# No match · **0 Coins**"

    def refresh(self) -> None:
        self.display.content = self._content()
        self.footer.content = self._footer()


class SlotsCommands:
    """Text Slots command and the shared game implementation."""

    bot: Fishie
    _slots_games: dict[int, SlotsSession]

    @cast(Any, commands.command)(
        name="slots",
        aliases=("slot",),
        extras={"usage": "[amount] [count]"},
    )
    async def slots(self, ctx: Context, *arguments: str) -> None:
        """Spin one or more weighted three-reel slots for at least 10 Coins."""

        amount: str | None = None
        count = 1
        tokens = [token for token in arguments if str(token).strip()]
        # ``slots <wager> <count>`` remains compatible with the original
        # command while allowing a spaced wager expression in the first
        # position (for example ``slots 1 hundred thousand 5``).
        if tokens:
            if len(tokens) > 1:
                try:
                    candidate = int(tokens[-1].replace(",", ""))
                except (TypeError, ValueError):
                    candidate = None
                if candidate is not None and (
                    1 <= candidate <= SLOTS_MAX_ROUNDS
                    or tokens[-2].replace(",", "").isdigit()
                ):
                    count = candidate
                    tokens.pop()
            amount = " ".join(tokens)
        await self._start_slots(ctx, amount, count)

    @guard_game_start
    async def _start_slots(
        self, ctx: Context, amount: object | None = None, count: int = 1
    ) -> None:
        checker = getattr(self, "_require_currency_tracking", None)
        if callable(checker) and not await cast(Any, self)._require_currency_tracking(
            ctx
        ):
            return
        user_id = int(ctx.author.id)
        active = self._slots_games.get(user_id)
        if active is not None:
            await ctx.send(
                "You already have an active Slots game.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        if not 1 <= count <= SLOTS_MAX_ROUNDS:
            await ctx.send(
                f"You can spin between 1 and {SLOTS_MAX_ROUNDS} slots at once.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        stake, stop = await cast(Any, self)._resolve_coin_amount(
            ctx, amount, default=SLOTS_DEFAULT_BID, minimum=SLOTS_MIN_BID
        )
        if stop or stake is None:
            return
        if stake < SLOTS_MIN_BID:
            await ctx.send(
                f"Bids must be at least {SLOTS_MIN_BID:,} Coins.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        try:
            wagers = await self.bot.currency.open_round(
                [(user_id, stake)] * count,
                SLOTS_SOURCE,
                max_payout=stake * int(max(high for _, high in SLOT_PAYOUTS.values())),
            )
        except CurrencyError as error:
            await ctx.send(str(error), allowed_mentions=discord.AllowedMentions.none())
            return
        try:
            games = [
                SlotsGame(ctx, user_id, stake, wager.id, reels=choose_reels())
                for wager in wagers
            ]
            session = SlotsSession(ctx, user_id, games)
            view = SlotsView(self, session)
            self._slots_games[user_id] = session
            session.message = await ctx.send(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
            session.task = asyncio.create_task(self._run_slots(session, view))
        except (Exception, asyncio.CancelledError):
            self._slots_games.pop(user_id, None)
            try:
                await self.bot.currency.settle_wagers(
                    {w.id: w.stake for w in wagers}, track_stats=False
                )
            except Exception:
                self.bot.logger.exception("Failed to refund unsent Slots round")
            raise

    async def _run_slots(self, session: SlotsSession, view: SlotsView) -> None:
        try:
            # Commit the whole spin before revealing any reels. Discord edits
            # can fail or be cancelled without turning a loss into a refund.
            for game in session.games:
                game.payout, game.multiplier, game.matching_symbol = _payout_for(
                    game.reels, game.stake
                )
            try:
                paid = await self.bot.currency.settle_wagers(
                    {game.wager_id: game.payout for game in session.games}
                )
            except Exception:
                self.bot.logger.exception("Failed to settle Slots round")
                paid = False
            if not paid:
                view.footer.content = "Wager settlement unconfirmed."
                if session.message is not None:
                    await session.message.edit(
                        view=view, allowed_mentions=discord.AllowedMentions.none()
                    )
                return
            for game in session.games:
                game.settled = True
            await asyncio.sleep(SLOTS_CURSOR_DELAY)
            for game in session.games:
                game.cursor_visible = True
            view.refresh()
            if session.message is not None:
                await session.message.edit(
                    view=view, allowed_mentions=discord.AllowedMentions.none()
                )
            for index in range(3):
                await asyncio.sleep(SLOTS_REVEAL_INTERVAL)
                for game in session.games:
                    game.revealed[index] = game.reels[index]
                    game.cursor = index + 1
                view.refresh()
                if session.message is not None:
                    await session.message.edit(
                        view=view, allowed_mentions=discord.AllowedMentions.none()
                    )
            for game in session.games:
                game.finished = True
            session.finished = True
            view.refresh()
            if session.message is not None:
                await session.message.edit(
                    view=view, allowed_mentions=discord.AllowedMentions.none()
                )
        except discord.HTTPException:
            self.bot.logger.warning("Could not display Slots round", exc_info=True)
        finally:
            if self._slots_games.get(session.user_id) is session:
                self._slots_games.pop(session.user_id)
