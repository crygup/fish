from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

import asyncpg

MAX_COIN_BALANCE = 9_000_000_000_000_000_000
# ``everything`` is kept as a distinct value instead of being converted to a
# number at parse time.  Callers must confirm it and resolve it against the
# user's current wallet, which prevents a stale balance from being wagered.
EVERYTHING_AMOUNT = "everything"

# Keep this wording next to the parser so every application-command option
# advertises the same accepted input.  Slash command options must remain
# strings: Discord validates an integer option before our parser can see it,
# which would reject useful forms such as ``1k`` or ``everything``.
COIN_AMOUNT_DESCRIPTION = (
    "Coin amount (e.g. 1,000, 1k, 1.1k, 1m, 1 hundred thousand, $1, or everything)."
)
OPTIONAL_COIN_AMOUNT_DESCRIPTION = "Optional Coin amount (e.g. 1,000, 1k, 1.1k, 1m, 1 hundred thousand, $1, or everything)."


class CoinAmountError(ValueError):
    """Raised when a user supplied Coin amount cannot be parsed."""


_COIN_SUFFIXES: dict[str, Decimal] = {
    "k": Decimal(1_000),
    "thousand": Decimal(1_000),
    "m": Decimal(1_000_000),
    "mil": Decimal(1_000_000),
    "million": Decimal(1_000_000),
    "b": Decimal(1_000_000_000),
    "bil": Decimal(1_000_000_000),
    "billion": Decimal(1_000_000_000),
}
_COIN_NUMBER_RE = re.compile(
    r"^(?P<number>\d+(?:\.\d+)?)\s*(?P<suffix>k|thousand|m|mil|million|b|bil|billion)?$",
    re.IGNORECASE,
)
_NUMBER_WORDS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}
_NUMBER_SCALES: dict[str, int] = {
    "hundred": 100,
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
}


def _parse_coin_words(text: str) -> Decimal | None:
    """Parse a small human-readable number such as ``1 hundred thousand``."""

    tokens = [token for token in re.split(r"[\s-]+", text) if token]
    if not tokens:
        return None
    # Numeric prefixes are useful in the common ``1 hundred thousand`` form.
    # Word numbers are accepted as a convenience too (``one thousand``).
    current = Decimal(0)
    total = Decimal(0)
    seen = False
    for token in tokens:
        if token.isdigit() or re.fullmatch(r"\d+\.\d+", token):
            value = Decimal(token)
            current += value
            seen = True
            continue
        word_value = _NUMBER_WORDS.get(token)
        if word_value is not None:
            current += Decimal(word_value)
            seen = True
            continue
        scale = _NUMBER_SCALES.get(token)
        if scale is None:
            return None
        seen = True
        if scale == 100:
            # ``one hundred`` and ``one hundred thousand``.
            current = (current or Decimal(1)) * scale
        else:
            total += (current or Decimal(1)) * scale
            current = Decimal(0)
    return total + current if seen else None


def parse_coin_amount(value: object) -> int | str:
    """Parse a user-facing Coin amount into whole Coins.

    Supported forms include comma separated numbers, suffixes (``1k``,
    ``1.1m``, ``1 mil``), simple number words (``1 hundred thousand``), and a
    leading dollar sign.  ``everything`` is returned as
    :data:`EVERYTHING_AMOUNT` so command handlers can confirm before reading
    the caller's wallet.  This parser deliberately performs no balance or
    minimum checks; those remain operation-specific.
    """

    if isinstance(value, bool):
        raise CoinAmountError("Enter a valid whole-number Coin amount.")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise CoinAmountError("Enter a valid whole-number Coin amount.")
        number = Decimal(str(value))
        if number != number.to_integral_value():
            raise CoinAmountError("Coin amounts must resolve to whole Coins.")
        return int(number)

    text = str(value or "").strip().casefold()
    if not text:
        raise CoinAmountError("Enter a valid Coin amount.")
    if text in {EVERYTHING_AMOUNT, "all", "max", "maximum"}:
        return EVERYTHING_AMOUNT
    text = text.replace(",", "").replace("$", "").strip()
    match = _COIN_NUMBER_RE.fullmatch(text)
    if match:
        try:
            number = Decimal(match.group("number"))
        except InvalidOperation as error:  # pragma: no cover - regex guards it.
            raise CoinAmountError("Enter a valid Coin amount.") from error
        suffix = match.group("suffix")
        if suffix:
            number *= _COIN_SUFFIXES[suffix.casefold()]
        if number != number.to_integral_value():
            number = number.to_integral_value(rounding=ROUND_HALF_UP)
        return int(number)
    words = _parse_coin_words(text)
    if words is not None:
        if words != words.to_integral_value():
            words = words.to_integral_value(rounding=ROUND_HALF_UP)
        return int(words)
    raise CoinAmountError(
        "Enter a valid Coin amount (for example `1,000`, `1k`, or `everything`)."
    )


# Keep a descriptive alias for callers that expose the parser outside of the
# Coins category (for example wager and ticket commands).
parse_currency_amount = parse_coin_amount


class CurrencyError(Exception):
    """Base exception for expected wallet operations."""


class InvalidAmount(CurrencyError):
    """Raised when a coin amount is outside an operation's limits."""


class InsufficientFunds(CurrencyError):
    def __init__(self, balance: int, required: int) -> None:
        self.balance = int(balance)
        self.required = int(required)
        missing = self.required - self.balance
        unit = "Coin" if missing == 1 else "Coins"
        super().__init__(f"You need {missing:,} more {unit}.")


class BalanceOverflow(CurrencyError):
    """Raised rather than allowing a wallet to overflow PostgreSQL BIGINT."""


@dataclass(frozen=True, slots=True)
class Wallet:
    user_id: int
    balance: int


@dataclass(frozen=True, slots=True)
class CurrencyTransfer:
    """Result of an atomic user-to-user Coins transfer.

    Both wallet updates and their corresponding ledger entries are committed
    in one database transaction, so callers never need to compensate for a
    debit that succeeded without a matching credit (or vice versa).
    """

    sender: Wallet
    recipient: Wallet
    amount: int


@dataclass(frozen=True, slots=True)
class CurrencyEarningSource:
    """Positive and negative wallet activity grouped by transaction source."""

    source: str
    earned: int = 0
    lost: int = 0

    @property
    def net(self) -> int:
        return self.earned - self.lost


@dataclass(frozen=True, slots=True)
class CurrencyEarnings:
    """A user's complete Coins earnings summary."""

    user_id: int
    earned: int = 0
    lost: int = 0
    sources: tuple[CurrencyEarningSource, ...] = ()

    @property
    def net(self) -> int:
        return self.earned - self.lost


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _wallet(row: Any) -> Wallet:
    return Wallet(user_id=int(row["user_id"]), balance=int(row["balance"]))


class WalletService:
    """Atomic persistence operations for Fishie's global Coins economy.

    Every balance-changing operation first locks the user's wallet row.  This
    makes simultaneous commands, game rewards, and wager settlements serialize
    without relying on an in-process lock that would be lost across bot workers.
    """

    def __init__(self, pool: Any) -> None:
        self.pool = pool
        self._click_reward_flusher: Callable[[int | None], Awaitable[None]] | None = (
            None
        )
        self._click_reward_flush_lock = asyncio.Lock()

    def set_click_reward_flusher(
        self, flusher: Callable[[int | None], Awaitable[None]] | None
    ) -> None:
        """Register the in-process click reward cache, when the Fun cog loads.

        The hook is optional so the service remains usable in migrations, tests,
        and workers that do not load the Fun extension.  A lock serializes
        concurrent wallet operations so each request sees its own pending
        click rewards.
        """

        self._click_reward_flusher = flusher

    async def _flush_click_rewards(self, user_id: int | None = None) -> None:
        flusher = self._click_reward_flusher
        if flusher is None:
            return
        # Serialize per-command flushes.  A single global "active" boolean
        # would let a concurrent wallet request skip its own pending rewards
        # while another user's flush was in progress.
        async with self._click_reward_flush_lock:
            flusher = self._click_reward_flusher
            if flusher is not None:
                await flusher(user_id)

    @staticmethod
    async def _locked_wallet(connection: Any, user_id: int) -> Wallet:
        await connection.execute(
            """
            INSERT INTO currency_wallets(user_id)
            VALUES ($1)
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id,
        )
        row = await connection.fetchrow(
            """
            SELECT user_id, balance
            FROM currency_wallets
            WHERE user_id = $1
            FOR UPDATE
            """,
            user_id,
        )
        if row is None:  # pragma: no cover - the INSERT makes this unreachable.
            raise RuntimeError("Failed to create currency wallet")
        return _wallet(row)

    async def get_wallet(self, user_id: int) -> Wallet:
        """Get a wallet, creating an empty one when it does not exist."""

        await self._flush_click_rewards(int(user_id))
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                return await self._locked_wallet(connection, int(user_id))

    async def get_profile_description(self, user_id: int) -> str | None:
        """Return the user's saved profile description, if they have one."""

        value = await self.pool.fetchval(
            "SELECT description FROM user_profiles WHERE user_id = $1",
            int(user_id),
        )
        text = str(value or "").strip()
        return text or None

    async def set_profile_description(
        self, user_id: int, description: str | None
    ) -> str | None:
        """Create, replace, or clear the user's profile description.

        Keeping this operation in the currency/profile service means both the
        text command and the nested profile app command use the same length and
        trimming rules.  An empty value removes the row instead of storing a
        meaningless blank description.
        """

        text = str(description or "").strip()
        if len(text) > 500:
            raise ValueError("Profile descriptions must be 500 characters or fewer.")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                if not text:
                    await connection.execute(
                        "DELETE FROM user_profiles WHERE user_id = $1",
                        int(user_id),
                    )
                    return None
                await connection.execute(
                    """
                    INSERT INTO user_profiles(user_id, description, updated_at)
                    VALUES ($1, $2, now())
                    ON CONFLICT (user_id) DO UPDATE
                    SET description = EXCLUDED.description,
                        updated_at = now()
                    """,
                    int(user_id),
                    text,
                )
        return text

    async def get_earnings(self, user_id: int) -> CurrencyEarnings:
        """Return all recorded Coins earnings and losses for a user.

        The transaction ledger is the source of truth here rather than the
        wallet balance: purchases, wagers, refunds, claims, and game rewards
        can all change a balance, and grouping by ``source`` lets the command
        explain where those changes came from.  Wager stakes are escrowed
        before a game starts, so they are deliberately omitted from the
        earnings view until the wager settles.  A settled wager contributes
        only its net result (payout minus stake): a 100-Coin stake that pays
        150 is +50 earned, while a losing 100-Coin stake is 100 lost.  This
        keeps the earnings view from presenting the same stake as both a loss
        and part of a later payout.

        Race and Lucky Roll use their older debit/credit pair rather than the
        durable ``currency_wagers`` table.  Their wager, refund, and win rows
        are therefore folded into one net result per game as well.
        """

        user_id = int(user_id)
        await self._flush_click_rewards(user_id)
        rows = await self.pool.fetch(
            """
            WITH direct_game_net AS (
                SELECT
                    CASE
                        WHEN source LIKE 'sea_animal_race_%'
                            THEN 'sea_animal_race_net'
                        WHEN source LIKE 'luckyroll_%'
                            THEN 'luckyroll_net'
                    END AS source,
                    COALESCE(SUM(amount), 0) AS net
                FROM currency_transactions
                WHERE user_id = $1
                  AND (
                      source LIKE 'sea_animal_race_%'
                      OR source LIKE 'luckyroll_%'
                  )
                GROUP BY 1
            ),
            direct_game AS (
                SELECT
                    source,
                    GREATEST(net, 0)::BIGINT AS earned,
                    GREATEST(-net, 0)::BIGINT AS lost
                FROM direct_game_net
            ),
            settled_wagers AS (
                SELECT
                    'wager_cashout:' || source AS source,
                    COALESCE(SUM(GREATEST(payout - stake, 0)), 0)::BIGINT
                        AS earned,
                    COALESCE(SUM(GREATEST(stake - payout, 0)), 0)::BIGINT
                        AS lost
                FROM currency_wagers
                WHERE user_id = $1
                  AND status <> 'open'
                GROUP BY source
            ),
            regular AS (
                SELECT
                    source,
                    COALESCE(SUM(amount) FILTER (WHERE amount > 0), 0)::BIGINT
                        AS earned,
                    COALESCE(SUM(-amount) FILTER (WHERE amount < 0), 0)::BIGINT
                        AS lost
                FROM currency_transactions
                WHERE user_id = $1
                  AND source NOT LIKE 'wager_stake:%'
                  AND source NOT LIKE 'wager_cashout:%'
                  AND source NOT LIKE 'sea_animal_race_%'
                  AND source NOT LIKE 'luckyroll_%'
                GROUP BY source
            ),
            combined AS (
                SELECT source, earned, lost FROM regular
                UNION ALL
                SELECT source, earned, lost FROM settled_wagers
                UNION ALL
                SELECT source, earned, lost FROM direct_game
            )
            SELECT
                source,
                SUM(earned)::BIGINT AS earned,
                SUM(lost)::BIGINT AS lost
            FROM combined
            GROUP BY source
            HAVING SUM(earned) <> 0 OR SUM(lost) <> 0
            ORDER BY (SUM(earned) + SUM(lost)) DESC, source ASC
            """,
            user_id,
        )
        earned = sum(int(row["earned"] or 0) for row in rows)
        lost = sum(int(row["lost"] or 0) for row in rows)
        return CurrencyEarnings(
            user_id=user_id,
            earned=earned,
            lost=lost,
            sources=tuple(
                CurrencyEarningSource(
                    source=str(row["source"]),
                    earned=int(row["earned"] or 0),
                    lost=int(row["lost"] or 0),
                )
                for row in rows
            ),
        )

    async def credit(
        self,
        user_id: int,
        amount: int,
        source: str,
        *,
        reference_key: str | None = None,
    ) -> Wallet:
        await self._flush_click_rewards(int(user_id))
        if amount <= 0:
            raise InvalidAmount("A credit must be at least 1 Coin.")
        if not source:
            raise ValueError("Currency transaction source cannot be empty")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, int(user_id))
                if reference_key is not None and await connection.fetchval(
                    """SELECT EXISTS(SELECT 1 FROM privacy_deleted_rows r
                       JOIN privacy_deletions d ON d.id=r.deletion_id
                       WHERE r.table_name='currency_transactions' AND d.expires_at>now()
                         AND r.before_data @> jsonb_build_object('user_id',$1::bigint,'reference_key',$2::text))""",
                    user_id,
                    reference_key,
                ):
                    # Pending erasure must not make a monthly reward replayable.
                    raise asyncpg.UniqueViolationError(
                        "Currency reward already granted"
                    )
                if amount > MAX_COIN_BALANCE - wallet.balance:
                    raise BalanceOverflow("This credit would exceed the wallet limit.")
                row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance + $2, updated_at = now()
                    WHERE user_id = $1
                    RETURNING user_id, balance
                    """,
                    user_id,
                    amount,
                )
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(
                        user_id, amount, source, reference_key
                    ) VALUES ($1, $2, $3, $4)
                    """,
                    user_id,
                    amount,
                    source,
                    reference_key,
                )
                return _wallet(row)

    async def debit(
        self,
        user_id: int,
        amount: int,
        source: str,
        *,
        reference_key: str | None = None,
    ) -> Wallet:
        await self._flush_click_rewards(int(user_id))
        if amount <= 0:
            raise InvalidAmount("A debit must be at least 1 Coin.")
        if not source:
            raise ValueError("Currency transaction source cannot be empty")
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, int(user_id))
                if wallet.balance < amount:
                    raise InsufficientFunds(wallet.balance, amount)
                row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance - $2, updated_at = now()
                    WHERE user_id = $1
                    RETURNING user_id, balance
                    """,
                    user_id,
                    amount,
                )
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(
                        user_id, amount, source, reference_key
                    ) VALUES ($1, $2, $3, $4)
                    """,
                    user_id,
                    -amount,
                    source,
                    reference_key,
                )
                return _wallet(row)

    async def transfer(
        self,
        sender_id: int,
        recipient_id: int,
        amount: int,
        *,
        source: str = "give",
        reference_key: str | None = None,
    ) -> CurrencyTransfer:
        """Move Coins between two users atomically.

        The wallet rows are locked in ID order.  That ordering is important
        because a transfer from A to B can run concurrently with a transfer
        from B to A; acquiring locks in caller order would allow those two
        requests to deadlock.  The sender is debited and the recipient is
        credited before either ledger entry is committed.
        """

        sender_id = int(sender_id)
        recipient_id = int(recipient_id)
        amount = int(amount)
        if sender_id == recipient_id:
            raise InvalidAmount("You cannot give Coins to yourself.")
        if amount <= 0:
            raise InvalidAmount("You must give at least 1 Coin.")
        if not source:
            raise ValueError("Currency transaction source cannot be empty")

        # Click rewards are held in-process and must be visible before we
        # validate either balance.  Flush each distinct account once before
        # taking database row locks.
        await self._flush_click_rewards(sender_id)
        await self._flush_click_rewards(recipient_id)
        reference = reference_key or f"transfer:{secrets.token_hex(12)}"
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallets: dict[int, Wallet] = {}
                for user_id in sorted((sender_id, recipient_id)):
                    wallets[user_id] = await self._locked_wallet(connection, user_id)
                sender = wallets[sender_id]
                recipient = wallets[recipient_id]
                if sender.balance < amount:
                    raise InsufficientFunds(sender.balance, amount)
                if amount > MAX_COIN_BALANCE - recipient.balance:
                    raise BalanceOverflow(
                        "This transfer would exceed the recipient's wallet limit."
                    )

                sender_row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance - $2, updated_at = now()
                    WHERE user_id = $1 AND balance >= $2
                    RETURNING user_id, balance
                    """,
                    sender_id,
                    amount,
                )
                if sender_row is None:
                    # The sender row was locked above, so this is defensive;
                    # retain the same public exception as debit().
                    raise InsufficientFunds(sender.balance, amount)
                recipient_row = await connection.fetchrow(
                    """
                    UPDATE currency_wallets
                    SET balance = balance + $2, updated_at = now()
                    WHERE user_id = $1
                    RETURNING user_id, balance
                    """,
                    recipient_id,
                    amount,
                )
                if recipient_row is None:  # pragma: no cover - locked row exists.
                    raise RuntimeError("Failed to update recipient currency wallet")
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(
                        user_id, amount, source, reference_key
                    ) VALUES ($1, $2, $3, $4), ($5, $6, $7, $4)
                    """,
                    sender_id,
                    -amount,
                    f"{source}_sent",
                    reference,
                    recipient_id,
                    amount,
                    f"{source}_received",
                )
                return CurrencyTransfer(
                    sender=_wallet(sender_row),
                    recipient=_wallet(recipient_row),
                    amount=amount,
                )
