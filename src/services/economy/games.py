from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from .wallet import (
    MAX_COIN_BALANCE,
    BalanceOverflow,
    CurrencyError,
    InsufficientFunds,
    InvalidAmount,
    WalletService,
    utc_now,
)

logger = logging.getLogger(__name__)

MIN_WAGER_STAKE = 10
MAX_WAGER_PAYOUT = 1_000_000_000_000_000_000
# A reservation must always fit through the refund path.
MAX_WAGER_STAKE = MAX_WAGER_PAYOUT
# Bot bids never exceed the largest human bid. Limit each seat accordingly.
LOBBY_SEATS = {"sea_animal_race": 5, "luckyroll": 6}

LOTTERY_TICKET_PRICE = 100
LOTTERY_STARTING_POOL = 1_000
MAX_LOTTERY_TICKETS_PER_PURCHASE = 1_000


def lottery_starting_pool(total_tickets: int = 0) -> int:
    """Return the seed pool for a round, scaled by ticket activity.

    A round starts at 1,000 Coins.  Every ticket adds three extra seed Coins,
    on top of its normal 100-Coin ticket contribution.  The bonus is
    intentionally uncapped so the starting contribution continues to scale
    with participation without changing ticket odds or the hourly draw.
    """

    try:
        count = max(0, int(total_tickets))
    except (TypeError, ValueError):
        count = 0
    return LOTTERY_STARTING_POOL + count * 3


WagerStatus = Literal["open", "lost", "cashed_out"]


class WagerNotFound(CurrencyError):
    """Raised when a wager reservation no longer exists."""


@dataclass(frozen=True, slots=True)
class Wager:
    id: int
    user_id: int
    source: str
    stake: int
    status: WagerStatus
    payout: int


@dataclass(frozen=True, slots=True)
class WagerSettlement:
    wager: Wager
    settled: bool
    balance: int | None = None


@dataclass(frozen=True, slots=True)
class LotteryTicket:
    """One ticket in an open lottery round."""

    id: int
    user_id: int
    ticket_digits: str


@dataclass(frozen=True, slots=True)
class LotteryStatus:
    """Current hourly lottery information for display."""

    round_start: datetime
    prize_pool: int
    total_tickets: int = 0
    user_tickets: int = 0

    @property
    def chance_percent(self) -> float:
        if self.total_tickets <= 0:
            return 0.0
        return self.user_tickets / self.total_tickets * 100


@dataclass(frozen=True, slots=True)
class LotteryPurchase:
    """Result of atomically buying tickets and reserving their Coins."""

    round_start: datetime
    tickets: tuple[str, ...]
    prize_pool: int
    wallet_balance: int


@dataclass(frozen=True, slots=True)
class LotteryDraw:
    """Committed result of one hourly lottery draw."""

    round_start: datetime
    prize_pool: int
    tickets: tuple[LotteryTicket, ...]
    winning_ticket: LotteryTicket | None
    drawn: bool


@dataclass(frozen=True, slots=True)
class GamblingStats:
    """Durable totals for a user's currency wagers.

    ``total_wagered`` is the amount reserved from the wallet, while
    ``total_earned`` is the amount paid back on settled winning wagers and
    ``total_lost`` is the stake from settled losing wagers.  Keeping both the
    amounts and outcome counts lets callers calculate win rates and net
    returns later without changing the wager history or exposing anything in
    the current commands.
    """

    user_id: int
    total_wagered: int = 0
    total_earned: int = 0
    total_lost: int = 0
    wins: int = 0
    losses: int = 0

    @property
    def wagers(self) -> int:
        return self.wins + self.losses

    @property
    def win_percentage(self) -> float:
        return (self.wins / self.wagers * 100) if self.wagers else 0.0

    @property
    def net(self) -> int:
        return self.total_earned - self.total_lost


def lottery_period_start(now: datetime | None = None) -> datetime:
    """Return the current UTC hour used by the hourly lottery."""

    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return current.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


def _wager(row: Any) -> Wager:
    return Wager(
        id=int(row["id"]),
        user_id=int(row["user_id"]),
        source=str(row["source"]),
        stake=int(row["stake"]),
        status=row["status"],
        payout=int(row["payout"]),
    )


def _gambling_stats(row: Any) -> GamblingStats:
    return GamblingStats(
        user_id=int(row["user_id"]),
        total_wagered=int(row["total_wagered"]),
        total_earned=int(row["total_earned"]),
        total_lost=int(row["total_lost"]),
        wins=int(row["wins"]),
        losses=int(row["losses"]),
    )


class Games(WalletService):
    """Lottery and wager settlement under the same wallet lock."""

    def __init__(self, pool: Any) -> None:
        super().__init__(pool)
        # Only used when even the initial write of a terminal result failed.
        self._unrecorded: dict[tuple[int, ...], tuple[dict[int, int], bool]] = {}

    async def purchase_lottery_tickets(
        self,
        user_id: int,
        amount: int = 1,
        *,
        now: datetime | None = None,
    ) -> LotteryPurchase:
        """Buy unique tickets for the current hourly lottery round.

        Ticket creation, the wallet debit, and the prize-pool increase are one
        transaction.  This keeps a concurrent purchase from observing a
        partially-created set of tickets or spending Coins without receiving
        tickets.
        """

        user_id = int(user_id)
        await self._flush_click_rewards(user_id)
        if not 1 <= int(amount) <= MAX_LOTTERY_TICKETS_PER_PURCHASE:
            raise InvalidAmount(
                "You can purchase between 1 and "
                f"{MAX_LOTTERY_TICKETS_PER_PURCHASE:,} tickets at a time."
            )
        amount = int(amount)
        cost = amount * LOTTERY_TICKET_PRICE
        period = lottery_period_start(now)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, user_id)
                if wallet.balance < cost:
                    raise InsufficientFunds(wallet.balance, cost)
                await connection.execute(
                    """
                    INSERT INTO lottery_rounds(round_start, prize_pool)
                    VALUES ($1, $2)
                    ON CONFLICT (round_start) DO NOTHING
                    """,
                    period,
                    lottery_starting_pool(),
                )
                round_row = await connection.fetchrow(
                    """
                    SELECT round_start, prize_pool, status
                    FROM lottery_rounds
                    WHERE round_start = $1
                    FOR UPDATE
                    """,
                    period,
                )
                if round_row is None or str(round_row["status"]) != "open":
                    raise InvalidAmount("This lottery round has already closed.")
                used_rows = await connection.fetch(
                    """
                    SELECT ticket_digits
                    FROM lottery_tickets
                    WHERE round_start = $1
                    """,
                    period,
                )
                used = {str(row["ticket_digits"]) for row in used_rows}
                previous_ticket_count = len(used)
                pool_bonus = lottery_starting_pool(previous_ticket_count + amount) - (
                    lottery_starting_pool(previous_ticket_count)
                )
                pool_increment = cost + pool_bonus
                digits: list[str] = []
                while len(digits) < amount:
                    candidate = f"{secrets.randbelow(1_000_000):06d}"
                    if candidate in used:
                        continue
                    used.add(candidate)
                    digits.append(candidate)
                for ticket_digits in digits:
                    await connection.execute(
                        """
                        INSERT INTO lottery_tickets(round_start, user_id, ticket_digits)
                        VALUES ($1, $2, $3)
                        """,
                        period,
                        user_id,
                        ticket_digits,
                    )
                updated_round = await connection.fetchrow(
                    """
                    UPDATE lottery_rounds
                    SET prize_pool = prize_pool + $2
                    WHERE round_start = $1
                      AND status = 'open'
                      AND prize_pool <= $3
                    RETURNING prize_pool
                    """,
                    period,
                    pool_increment,
                    MAX_COIN_BALANCE - pool_increment,
                )
                if updated_round is None:
                    raise BalanceOverflow("This lottery prize pool is too large.")
                wallet_row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance - $2, updated_at = now()
                    WHERE user_id = $1 AND balance >= $2
                    RETURNING user_id, balance
                    """,
                    user_id,
                    cost,
                )
                if wallet_row is None:
                    raise InsufficientFunds(wallet.balance, cost)
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(user_id, amount, source)
                    VALUES ($1, $2, 'lottery_ticket')
                    """,
                    user_id,
                    -cost,
                )
                return LotteryPurchase(
                    round_start=period,
                    tickets=tuple(digits),
                    prize_pool=int(updated_round["prize_pool"]),
                    wallet_balance=int(wallet_row["balance"]),
                )

    async def get_lottery_status(
        self,
        user_id: int,
        *,
        now: datetime | None = None,
    ) -> LotteryStatus:
        """Return the current round's pool, ticket counts, and chance."""

        period = lottery_period_start(now)
        row = await self.pool.fetchrow(
            """
            SELECT prize_pool
            FROM lottery_rounds
            WHERE round_start = $1 AND status = 'open'
            """,
            period,
        )
        total = await self.pool.fetchval(
            """
            SELECT COUNT(*)
            FROM lottery_tickets
            WHERE round_start = $1
            """,
            period,
        )
        user_total = await self.pool.fetchval(
            """
            SELECT COUNT(*)
            FROM lottery_tickets
            WHERE round_start = $1 AND user_id = $2
            """,
            period,
            int(user_id),
        )
        return LotteryStatus(
            round_start=period,
            prize_pool=(
                int(row["prize_pool"])
                if row is not None
                else lottery_starting_pool(int(total or 0))
            ),
            total_tickets=int(total or 0),
            user_tickets=int(user_total or 0),
        )

    async def get_lottery_ticket_count(self, user_id: int) -> int:
        """Return the user's active tickets in the current round."""

        return int(
            await self.pool.fetchval(
                """
                SELECT COUNT(*)
                FROM lottery_tickets
                WHERE round_start = $1 AND user_id = $2
                """,
                lottery_period_start(),
                int(user_id),
            )
            or 0
        )

    async def draw_lottery_round(
        self,
        round_start: datetime,
    ) -> LotteryDraw | None:
        """Draw and settle one round exactly once under a row lock."""

        period = lottery_period_start(round_start)
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                round_row = await connection.fetchrow(
                    """
                    SELECT round_start, prize_pool, status
                    FROM lottery_rounds
                    WHERE round_start = $1
                    FOR UPDATE
                    """,
                    period,
                )
                if round_row is None or str(round_row["status"]) != "open":
                    return None
                ticket_rows = await connection.fetch(
                    """
                    SELECT id, user_id, ticket_digits
                    FROM lottery_tickets
                    WHERE round_start = $1
                    ORDER BY id
                    """,
                    period,
                )
                tickets = tuple(
                    LotteryTicket(
                        id=int(row["id"]),
                        user_id=int(row["user_id"]),
                        ticket_digits=str(row["ticket_digits"]),
                    )
                    for row in ticket_rows
                )
                if not tickets:
                    await connection.execute(
                        """
                        UPDATE lottery_rounds
                        SET status = 'no_winner', drawn_at = now()
                        WHERE round_start = $1 AND status = 'open'
                        """,
                        period,
                    )
                    return LotteryDraw(
                        round_start=period,
                        prize_pool=int(round_row["prize_pool"]),
                        tickets=(),
                        winning_ticket=None,
                        drawn=True,
                    )
                winning_ticket = secrets.choice(tickets)
                prize_pool = int(round_row["prize_pool"])
                wallet = await self._locked_wallet(connection, winning_ticket.user_id)
                if prize_pool > MAX_COIN_BALANCE - wallet.balance:
                    raise BalanceOverflow(
                        "This lottery prize would exceed the wallet limit."
                    )
                wallet_row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance + $2, updated_at = now()
                    WHERE user_id = $1
                    RETURNING balance
                    """,
                    winning_ticket.user_id,
                    prize_pool,
                )
                if wallet_row is None:  # pragma: no cover - locked wallet exists.
                    raise RuntimeError("Failed to credit the lottery winner")
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(
                        user_id, amount, source, reference_key
                    ) VALUES ($1, $2, 'lottery_win', $3)
                    """,
                    winning_ticket.user_id,
                    prize_pool,
                    f"lottery:{period.isoformat()}",
                )
                await connection.execute(
                    """
                    UPDATE lottery_rounds
                    SET status = 'drawn', winning_ticket = $2,
                        winner_user_id = $3, drawn_at = now()
                    WHERE round_start = $1 AND status = 'open'
                    """,
                    period,
                    winning_ticket.ticket_digits,
                    winning_ticket.user_id,
                )
                await connection.execute(
                    "DELETE FROM lottery_tickets WHERE round_start = $1", period
                )
                return LotteryDraw(
                    round_start=period,
                    prize_pool=prize_pool,
                    tickets=tickets,
                    winning_ticket=winning_ticket,
                    drawn=True,
                )

    async def get_gambling_stats(self, user_id: int) -> GamblingStats:
        """Return persisted wagering totals without creating a wallet.

        The stats table is intentionally separate from transaction history so
        reporting can remain cheap as the transaction log grows.  Users who
        have never wagered simply receive an all-zero result.
        """

        async with self.pool.acquire() as connection:
            row = await connection.fetchrow(
                """
                SELECT user_id, total_wagered, total_earned, total_lost,
                       wins, losses
                FROM currency_gambling_stats
                WHERE user_id = $1
                """,
                int(user_id),
            )
        if row is None:
            return GamblingStats(user_id=int(user_id))
        return _gambling_stats(row)

    async def get_total_game_losses(self) -> int:
        """Return the total Coins lost in settled games across all users.

        This is a house-facing display metric, rather than a wallet balance.
        It intentionally reads only game outcome tables: regular wager losses
        are kept in ``currency_gambling_stats`` while the race and Lucky Roll
        games maintain their own loss totals.  Purchases, sales, developer
        adjustments, transfers, and other wallet activity are therefore not
        included.
        """

        row = await self.pool.fetchrow("""
            SELECT
                COALESCE((
                    SELECT SUM(total_lost)
                    FROM currency_gambling_stats
                ), 0)
                + COALESCE((
                    SELECT SUM(coins_lost)
                    FROM sea_animal_race_stats
                ), 0)
                + COALESCE((
                    SELECT SUM(coins_lost)
                    FROM lucky_roll_stats
                ), 0) AS total_lost
            """)
        return int(row["total_lost"] or 0) if row is not None else 0

    async def open_wager(
        self,
        user_id: int,
        stake: int,
        source: str = "higher_lower",
        *,
        max_stake: int | None = None,
        max_payout: int | None = None,
        parent_id: int | None = None,
    ) -> Wager:
        if max_stake is not None and stake > max_stake:
            raise InvalidAmount(f"The maximum wager is {max_stake:,} Coins.")
        wagers = await self.open_round(
            [(user_id, stake)], source, max_payout=max_payout, parent_id=parent_id
        )
        return wagers[0]

    async def open_duel(self, stakes: dict[int, int], source: str) -> dict[int, int]:
        if len(stakes) != 2:
            raise InvalidAmount("A duel needs two players.")
        wagers = await self.open_round(
            list(stakes.items()), source, max_payout=sum(stakes.values())
        )
        return {wager.user_id: wager.id for wager in wagers}

    async def open_round(
        self,
        entries: list[tuple[int, int]],
        source: str,
        *,
        max_payout: int | None = None,
        parent_id: int | None = None,
    ) -> list[Wager]:
        """Reserve all bids or spins together, locking wallets in player order."""
        if not source or not entries:
            raise ValueError("A wager needs a source and at least one entry.")
        if any(stake < MIN_WAGER_STAKE for _, stake in entries):
            raise InvalidAmount(f"A wager must be at least {MIN_WAGER_STAKE} Coins.")
        seat_limit = MAX_WAGER_STAKE // LOBBY_SEATS.get(source, 1)
        if any(stake > seat_limit for _, stake in entries) or (
            max_payout is not None and max_payout > MAX_WAGER_PAYOUT
        ):
            raise InvalidAmount("That bet could exceed the payout limit.")
        users = sorted({user_id for user_id, _ in entries})
        for user_id in users:
            await self._flush_click_rewards(user_id)
        async with self.pool.acquire() as connection, connection.transaction():
            if parent_id is not None:
                # Another lobby seat may join a peer's reservation. A double
                # can only join the player's own, still-open hand.
                parent = await connection.fetchval(
                    """
                    SELECT COALESCE(round_id, id) FROM currency_wagers
                    WHERE id = $1 AND (user_id = $2 OR $4::boolean)
                      AND source = $3 AND status = 'open' AND pending_payout IS NULL
                    FOR UPDATE
                    """,
                    parent_id,
                    users[0],
                    source,
                    source in LOBBY_SEATS,
                )
                if not parent or len(entries) != 1:
                    raise InvalidAmount("That round has already ended.")
                parent_id = parent
            for user_id in users:
                wallet = await self._locked_wallet(connection, user_id)
                bids = [stake for owner, stake in entries if owner == user_id]
                total = sum(bids)
                if wallet.balance < total:
                    raise InsufficientFunds(wallet.balance, total)
                if (
                    max_payout
                    and wallet.balance - total + len(bids) * max_payout
                    > MAX_COIN_BALANCE
                ):
                    raise BalanceOverflow("This bet could exceed the wallet limit.")

            wagers: list[Wager] = []
            for user_id, stake in entries:
                row = await connection.fetchrow(
                    """
                    INSERT INTO currency_wagers(user_id, source, stake, round_id)
                    VALUES ($1, $2, $3, $4)
                    RETURNING id, user_id, source, stake, status, payout
                    """,
                    user_id,
                    source,
                    stake,
                    parent_id,
                )
                wager = _wager(row)
                parent_id = parent_id or wager.id
                wagers.append(wager)
                await connection.execute(
                    """
                    UPDATE currency_wallets
                    SET balance = balance - $2, updated_at = now()
                    WHERE user_id = $1
                    """,
                    user_id,
                    stake,
                )
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(
                        user_id, amount, source, reference_key
                    ) VALUES ($1, $2, $3, $4)
                    """,
                    user_id,
                    -stake,
                    f"{source}_wager"
                    if source in LOBBY_SEATS
                    else f"wager_stake:{source}",
                    f"wager:{wager.id}:stake",
                )
                if source in LOBBY_SEATS:
                    continue  # These games have their own leaderboards.
                await connection.execute(
                    """
                    INSERT INTO currency_gambling_stats(
                        user_id, total_wagered
                    ) VALUES ($1, $2)
                    ON CONFLICT (user_id) DO UPDATE
                    SET total_wagered = currency_gambling_stats.total_wagered
                        + EXCLUDED.total_wagered,
                        updated_at = now()
                    """,
                    user_id,
                    stake,
                )
            return wagers

    async def change_lobby_bid(self, wager_id: int, user_id: int, amount: int) -> None:
        """Set a seat's total bid, or withdraw it. Retrying the same total is safe."""
        await self._flush_click_rewards(user_id)
        async with self.pool.acquire() as connection, connection.transaction():
            row = await connection.fetchrow(
                """
                SELECT id, user_id, source, stake, status, payout, pending_payout
                FROM currency_wagers WHERE id = $1 AND user_id = $2 FOR UPDATE
                """,
                wager_id,
                user_id,
            )
            if not row or row["source"] not in LOBBY_SEATS:
                raise WagerNotFound("That lobby bid does not exist.")
            wager = _wager(row)
            if (
                not amount
                and wager.status == "cashed_out"
                and wager.payout == wager.stake
            ):
                return
            if wager.status != "open" or row["pending_payout"] is not None:
                raise InvalidAmount("That lobby is closed.")
            if not amount:
                await self._pay_wager(connection, wager, wager.stake, False)
                return
            limit = MAX_WAGER_PAYOUT // LOBBY_SEATS[wager.source]
            if not MIN_WAGER_STAKE <= amount <= limit:
                raise InvalidAmount("That bid is outside the lobby limits.")
            delta = wager.stake - amount
            if not delta:
                return
            wallet = await self._locked_wallet(connection, user_id)
            if wallet.balance + delta < 0:
                raise InsufficientFunds(wallet.balance, -delta)
            if wallet.balance + delta > MAX_COIN_BALANCE:
                raise BalanceOverflow("This refund would exceed the wallet limit.")
            await connection.execute(
                "UPDATE currency_wallets SET balance = balance + $2, updated_at = now() WHERE user_id = $1",
                user_id,
                delta,
            )
            await connection.execute(
                "UPDATE currency_wagers SET stake = $2, last_active_at = now() WHERE id = $1",
                wager_id,
                amount,
            )
            await connection.execute(
                "INSERT INTO currency_transactions(user_id, amount, source) VALUES ($1, $2, $3)",
                user_id,
                delta,
                f"{wager.source}_refund" if delta > 0 else f"{wager.source}_wager",
            )

    async def settle_lobby(self, payouts: dict[int, int]) -> bool:
        """A retry can observe a round already paid by the recovery worker."""
        results = await self._settle_round(payouts, True)
        return all(
            result.wager.source in LOBBY_SEATS
            and result.wager.status != "open"
            and result.wager.payout == payouts[result.wager.id]
            for result in results
        )

    async def settle_duel(
        self, wager_ids: dict[int, int], stakes: dict[int, int], winner_id: int | None
    ) -> bool:
        if len(set(wager_ids.values())) != 2 or wager_ids.keys() != stakes.keys():
            raise InvalidAmount("Both bids are required to settle a duel.")
        if winner_id is None:
            payouts = {
                wager_id: stakes[player] for player, wager_id in wager_ids.items()
            }
        else:
            if winner_id not in stakes:
                raise InvalidAmount("Unknown winner.")
            pot = sum(stakes.values())
            payouts = {
                wager_id: pot if player == winner_id else 0
                for player, wager_id in wager_ids.items()
            }
        return await self.settle_wagers(payouts, track_stats=winner_id is not None)

    async def settle_wager(
        self,
        wager_id: int,
        payout: int,
        *,
        track_stats: bool = True,
        retry_on_failure: bool = True,
    ) -> WagerSettlement:
        results = await self._settle_round(
            {wager_id: payout}, track_stats, retry_on_failure=retry_on_failure
        )
        return results[0]

    async def settle_wagers(
        self, payouts: dict[int, int], *, track_stats: bool = True
    ) -> bool:
        results = await self._settle_round(payouts, track_stats)
        return all(result.settled for result in results)

    @staticmethod
    async def _lock_round(
        connection: Any,
        payouts: dict[int, int],
        track_stats: bool,
        stale_before: datetime | None = None,
    ) -> tuple[list[Wager], bool]:
        ids = sorted(payouts)
        rows = await connection.fetch(
            """
            SELECT id, user_id, source, stake, status, payout,
                   COALESCE(round_id, id) AS round_id,
                   COALESCE(last_active_at, created_at) AS active_at,
                   pending_payout, pending_stats
            FROM currency_wagers WHERE id = ANY($1::bigint[])
            ORDER BY id FOR UPDATE
            """,
            ids,
        )
        if len(rows) != len(ids):
            raise WagerNotFound("One or more wagers no longer exist.")
        wagers = [_wager(row) for row in rows]
        if any(w.status != "open" for w in wagers):
            return wagers, False
        if len({row["round_id"] for row in rows}) != 1:
            raise InvalidAmount("Wagers must belong to the same round.")
        # Recheck after taking the locks: a double or heartbeat may have
        # committed since recovery selected this round.
        if await connection.fetchval(
            """
            SELECT EXISTS (
                SELECT 1 FROM currency_wagers WHERE status = 'open'
                  AND COALESCE(round_id, id) = ANY($1::bigint[])
                  AND NOT (id = ANY($2::bigint[]))
            )
            """,
            [row["round_id"] for row in rows],
            ids,
        ):
            return wagers, False
        if wagers[0].source in LOBBY_SEATS and track_stats:
            # The pot also includes bot bids; a bot win pays nobody.
            winners = [amount for amount in payouts.values() if amount]
            if len(winners) > 1 or (
                winners and winners[0] < sum(w.stake for w in wagers)
            ):
                raise InvalidAmount("Invalid lobby result.")
        elif len({w.user_id for w in wagers}) > 1:
            pot = sum(w.stake for w in wagers)
            if track_stats:
                # A forfeit can pay zero, but a win must use the actual pot.
                if sum(payouts.values()) not in (0, pot):
                    raise InvalidAmount("Duel payouts do not match the bids.")
            elif any(payouts[w.id] != w.stake for w in wagers):
                raise InvalidAmount("Refunds must match the original bids.")
        for row in rows:
            # Recovery alone may return an old, oversized stake in full.
            amount = payouts[row["id"]]
            if amount > MAX_WAGER_PAYOUT and (track_stats or amount != row["stake"]):
                raise InvalidAmount(
                    "Only an exact stake refund may exceed the payout limit."
                )
            if row["pending_payout"] is not None:
                if (
                    payouts[row["id"]] != row["pending_payout"]
                    or track_stats != row["pending_stats"]
                ):
                    return wagers, False
            elif stale_before is not None and row["active_at"] > stale_before:
                return wagers, False

        return wagers, True

    async def _record_result(
        self, payouts: dict[int, int], track_stats: bool
    ) -> list[Wager]:
        """Persist a final outcome before any wallet operations can fail."""
        ids = sorted(payouts)
        key = tuple(ids)
        try:
            async with self.pool.acquire() as connection, connection.transaction():
                wagers, payable = await self._lock_round(
                    connection, payouts, track_stats
                )
                if payable:
                    await connection.execute(
                        """
                        UPDATE currency_wagers AS w
                        SET pending_payout = outcome.amount, pending_stats = $3
                        FROM unnest($1::bigint[], $2::bigint[]) AS outcome(id, amount)
                        WHERE w.id = outcome.id AND w.pending_payout IS NULL
                        """,
                        ids,
                        [payouts[i] for i in ids],
                        track_stats,
                    )
        except (WagerNotFound, InvalidAmount):
            self._unrecorded.pop(key, None)
            raise
        except (Exception, asyncio.CancelledError):
            self._unrecorded.setdefault(key, (payouts.copy(), track_stats))
            raise
        self._unrecorded.pop(key, None)
        return [] if payable else wagers

    async def _settle_round(
        self,
        payouts: dict[int, int],
        track_stats: bool,
        *,
        stale_before: datetime | None = None,
        retry_on_failure: bool = True,
    ) -> list[WagerSettlement]:
        if not payouts or any(
            value < 0 or (value > MAX_WAGER_PAYOUT and stale_before is None)
            for value in payouts.values()
        ):
            raise InvalidAmount(
                f"A payout must be between 0 and {MAX_WAGER_PAYOUT:,} Coins."
            )
        ids = sorted(payouts)
        queued = self._unrecorded.get(tuple(ids))
        if queued is not None and queued != (payouts, track_stats):
            raise InvalidAmount("A different outcome is awaiting payment.")
        if retry_on_failure and stale_before is None:
            unchanged = await self._record_result(payouts, track_stats)
            if unchanged:
                return [WagerSettlement(wager=w, settled=False) for w in unchanged]

        # Click rewards use a separate wallet transaction, so flush before locking.
        if self._click_reward_flusher is not None:
            owners = await self.pool.fetch(
                "SELECT DISTINCT user_id FROM currency_wagers WHERE id = ANY($1::bigint[])",
                ids,
            )
            for owner in owners:
                await self._flush_click_rewards(owner["user_id"])

        async with self.pool.acquire() as connection, connection.transaction():
            wagers, payable = await self._lock_round(
                connection, payouts, track_stats, stale_before
            )
            if not payable:
                return [WagerSettlement(wager=w, settled=False) for w in wagers]
            # Reserve and settle take every wallet before any stats row.
            await connection.fetch(
                "SELECT user_id FROM currency_wallets WHERE user_id = ANY($1::bigint[]) "
                "ORDER BY user_id FOR UPDATE",
                [w.user_id for w in wagers],
            )
            return [
                await self._pay_wager(connection, w, payouts[w.id], track_stats)
                for w in wagers
            ]

    async def _pay_wager(
        self, connection: Any, wager: Wager, payout: int, track_stats: bool
    ) -> WagerSettlement:
        status: WagerStatus = "cashed_out" if payout else "lost"
        balance: int | None = None
        if payout:
            wallet_row = await connection.fetchrow(
                """
                UPDATE currency_wallets
                SET balance = balance + $2, updated_at = now()
                WHERE user_id = $1
                  AND balance <= $3
                RETURNING user_id, balance
                """,
                wager.user_id,
                payout,
                MAX_COIN_BALANCE - payout,
            )
            if wallet_row is None:
                raise BalanceOverflow("This payout would exceed the wallet limit.")
            balance = int(wallet_row["balance"])
            source = f"wager_cashout:{wager.source}"
            if wager.source in LOBBY_SEATS:
                source = (
                    f"{wager.source}_win" if track_stats else f"{wager.source}_refund"
                )
            await connection.execute(
                """
                INSERT INTO currency_transactions(
                    user_id, amount, source, reference_key
                ) VALUES ($1, $2, $3, $4)
                """,
                wager.user_id,
                payout,
                source,
                f"wager:{wager.id}:cashout",
            )

        settled_row = await connection.fetchrow(
            """
            UPDATE currency_wagers
            SET status = $2, payout = $3, settled_at = now(),
                pending_payout = NULL, pending_stats = NULL
            WHERE id = $1
            RETURNING id, user_id, source, stake, status, payout
            """,
            wager.id,
            status,
            payout,
        )
        if wager.source in LOBBY_SEATS:
            track_stats = False
        if track_stats and status == "cashed_out":
            await connection.execute(
                """
                INSERT INTO currency_gambling_stats(
                    user_id, total_earned, wins
                ) VALUES ($1, $2, 1)
                ON CONFLICT (user_id) DO UPDATE
                SET total_earned = currency_gambling_stats.total_earned
                    + EXCLUDED.total_earned,
                    wins = currency_gambling_stats.wins + 1,
                    updated_at = now()
                """,
                wager.user_id,
                payout,
            )
        elif track_stats:
            await connection.execute(
                """
                INSERT INTO currency_gambling_stats(
                    user_id, total_lost, losses
                ) VALUES ($1, $2, 1)
                ON CONFLICT (user_id) DO UPDATE
                SET total_lost = currency_gambling_stats.total_lost
                    + EXCLUDED.total_lost,
                    losses = currency_gambling_stats.losses + 1,
                    updated_at = now()
                """,
                wager.user_id,
                wager.stake,
            )
        return WagerSettlement(wager=_wager(settled_row), settled=True, balance=balance)

    async def recover_stale_wagers(
        self,
        *,
        older_than: timedelta = timedelta(minutes=15),
        now: datetime | None = None,
        exclude_wager_ids: Collection[int] = (),
    ) -> int:
        """Refresh live rounds, retry failed results and refund abandoned rounds."""
        if older_than < timedelta():
            raise ValueError("Stale wager age cannot be negative")
        current = now or utc_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        cutoff = current.astimezone(timezone.utc) - older_than
        active = set(exclude_wager_ids)
        for key, (outcome, track_stats) in list(self._unrecorded.items()):
            try:
                await self._record_result(outcome, track_stats)
            except Exception:
                active.update(key)
                logger.exception("Could not save final wager result for %s", key)
        if active:
            await self.pool.execute(
                """
                UPDATE currency_wagers SET last_active_at = $2
                WHERE id = ANY($1::bigint[]) AND status = 'open' AND pending_payout IS NULL
                """,
                sorted(active),
                current,
            )
        rounds = await self.pool.fetch(
            """
            SELECT COALESCE(round_id, id) AS round_id,
                   array_agg(id ORDER BY id) AS ids,
                   array_agg(COALESCE(pending_payout, stake) ORDER BY id) AS amounts,
                   bool_or(pending_stats) AS track_stats
            FROM currency_wagers WHERE status = 'open'
            GROUP BY COALESCE(round_id, id)
            HAVING bool_and(pending_payout IS NOT NULL)
                OR max(COALESCE(last_active_at, created_at)) <= $1
            ORDER BY round_id
            """,
            cutoff,
        )
        recovered = 0
        for row in rounds:
            if not set(row["ids"]).isdisjoint(active):
                continue
            try:
                payouts = dict(zip(row["ids"], row["amounts"], strict=True))
                results = await self._settle_round(
                    payouts, bool(row["track_stats"]), stale_before=cutoff
                )
                recovered += sum(result.settled for result in results)
            except Exception:
                logger.exception("Could not recover wager round %s", row["round_id"])
        return recovered
