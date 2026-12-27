from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from dateutil import tz
from dateutil.relativedelta import relativedelta

from utils.credentials import birthday_reward_subject

from .wallet import (
    MAX_COIN_BALANCE,
    BalanceOverflow,
    InvalidAmount,
    Wallet,
    WalletService,
    _wallet,
    utc_now,
)

ClaimType = Literal["daily", "weekly"]


@dataclass(frozen=True, slots=True)
class ClaimResult:
    wallet: Wallet
    claim_type: ClaimType
    period_start: date
    claimed: bool
    base_amount: int
    bonus_amount: int
    streak: int = 0
    streak_bonus_amount: int = 0

    @property
    def amount(self) -> int:
        return self.base_amount + self.bonus_amount + self.streak_bonus_amount


def claim_period_start(claim_type: ClaimType, now: datetime | None = None) -> date:
    """Return the UTC calendar bucket for a recurring currency claim."""

    current = now or utc_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    day = current.astimezone(timezone.utc).date()
    if claim_type == "daily":
        return day
    if claim_type == "weekly":
        # Reputation weeks and currency weeks both reset on Sunday at 00:00 UTC.
        return day - timedelta(days=(day.weekday() + 1) % 7)
    raise ValueError(f"Unknown claim type: {claim_type}")


def next_claim_reset(claim_type: ClaimType, now: datetime | None = None) -> datetime:
    current = now or utc_now()
    period = claim_period_start(claim_type, current)
    days = 1 if claim_type == "daily" else 7
    return datetime.combine(
        period + timedelta(days=days), datetime.min.time(), tzinfo=timezone.utc
    )


class Rewards(WalletService):
    """Claims, birthday credits and capped game rewards."""

    async def award_birthday(self, user_id: int) -> bool:
        """Credit a birthday once per calendar year elapsed, atomically."""
        await self._flush_click_rewards(int(user_id))
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                subject = birthday_reward_subject(user_id)
                await connection.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", subject
                )
                birthday = await connection.fetchrow(
                    """SELECT b.month, b.day, s.timezone, r.last_awarded_on
                    FROM user_birthdays b
                    LEFT JOIN user_settings s USING (user_id)
                    LEFT JOIN birthday_rewards r USING (user_id)
                    WHERE b.user_id = $1
                      AND COALESCE(s.tracking_enabled, true)
                      AND COALESCE(s.currency_tracking_enabled, true)""",
                    user_id,
                )
                if birthday is None:
                    return False
                zone = tz.gettz(birthday["timezone"]) if birthday["timezone"] else None
                now = datetime.now(timezone.utc)
                local_now = now.astimezone(zone or timezone.utc)
                if (local_now.month, local_now.day) != (
                    birthday["month"],
                    birthday["day"],
                ):
                    return False
                eligible_at = await connection.fetchval(
                    "SELECT eligible_at FROM reward_cooldowns WHERE subject_hash = $1",
                    subject,
                )
                if eligible_at is not None and now < eligible_at:
                    return False
                last_awarded = birthday["last_awarded_on"]
                if (
                    last_awarded is not None
                    and last_awarded + relativedelta(years=1) > local_now.date()
                ):
                    return False
                wallet = await self._locked_wallet(connection, int(user_id))
                if 50_000 > MAX_COIN_BALANCE - wallet.balance:
                    raise BalanceOverflow("This credit would exceed the wallet limit.")
                await connection.execute(
                    "UPDATE currency_wallets SET balance = balance + 50000, updated_at = now() WHERE user_id = $1",
                    user_id,
                )
                await connection.execute(
                    "INSERT INTO currency_transactions (user_id, amount, source) VALUES ($1, 50000, 'birthday')",
                    user_id,
                )
                await connection.execute(
                    """
                    INSERT INTO birthday_rewards (user_id, last_awarded_on)
                    VALUES ($1, $2)
                    ON CONFLICT (user_id) DO UPDATE SET last_awarded_on = EXCLUDED.last_awarded_on
                    """,
                    user_id,
                    local_now.date(),
                )
                await connection.execute(
                    """INSERT INTO reward_cooldowns(subject_hash, eligible_at)
                    VALUES ($1, $2) ON CONFLICT (subject_hash)
                    DO UPDATE SET eligible_at = EXCLUDED.eligible_at""",
                    subject,
                    now + relativedelta(years=1),
                )
                return True

    async def claim(
        self,
        user_id: int,
        claim_type: ClaimType,
        base_amount: int,
        bonus_amount: int = 0,
        *,
        streak_bonus_per_period: int = 0,
        now: datetime | None = None,
    ) -> ClaimResult:
        await self._flush_click_rewards(int(user_id))
        if base_amount <= 0 or bonus_amount < 0 or streak_bonus_per_period < 0:
            raise InvalidAmount("Claim amounts cannot be negative or empty.")
        period_start = claim_period_start(claim_type, now)
        previous_period = period_start - timedelta(
            days=1 if claim_type == "daily" else 7
        )
        async with self.pool.acquire() as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, int(user_id))
                archived = await connection.fetchval(
                    """SELECT r.before_data FROM privacy_deleted_rows r
                       JOIN privacy_deletions d ON d.id=r.deletion_id
                       WHERE r.table_name='currency_claims' AND r.after_data IS NULL
                         AND d.expires_at>now()
                         AND r.before_data @> jsonb_build_object(
                             'user_id', $1::bigint, 'claim_type', $2::text, 'period_start', $3::text)
                       LIMIT 1""",
                    user_id,
                    claim_type,
                    period_start.isoformat(),
                )
                if archived:
                    import json

                    previous_claim = (
                        json.loads(archived) if isinstance(archived, str) else archived
                    )
                    return ClaimResult(
                        wallet=wallet,
                        claim_type=claim_type,
                        period_start=period_start,
                        claimed=False,
                        base_amount=int(previous_claim["base_amount"]),
                        bonus_amount=int(previous_claim["bonus_amount"]),
                        streak=int(previous_claim["streak"]),
                        streak_bonus_amount=int(previous_claim["streak_bonus_amount"]),
                    )
                previous = await connection.fetchrow(
                    """
                    SELECT streak
                    FROM currency_claims
                    WHERE user_id = $1 AND claim_type = $2 AND period_start = $3
                    """,
                    user_id,
                    claim_type,
                    previous_period,
                )
                streak = int(previous["streak"]) + 1 if previous else 1
                streak_bonus_amount = streak * streak_bonus_per_period
                amount = base_amount + bonus_amount + streak_bonus_amount
                inserted = await connection.fetchrow(
                    """
                    INSERT INTO currency_claims(
                        user_id, claim_type, period_start, base_amount,
                        bonus_amount, streak, streak_bonus_amount
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    ON CONFLICT (user_id, claim_type, period_start) DO NOTHING
                    RETURNING base_amount, bonus_amount, streak, streak_bonus_amount
                    """,
                    user_id,
                    claim_type,
                    period_start,
                    base_amount,
                    bonus_amount,
                    streak,
                    streak_bonus_amount,
                )
                if inserted is None:
                    previous = await connection.fetchrow(
                        """
                        SELECT base_amount, bonus_amount, streak, streak_bonus_amount
                        FROM currency_claims
                        WHERE user_id = $1 AND claim_type = $2 AND period_start = $3
                        """,
                        user_id,
                        claim_type,
                        period_start,
                    )
                    return ClaimResult(
                        wallet=wallet,
                        claim_type=claim_type,
                        period_start=period_start,
                        claimed=False,
                        base_amount=int(previous["base_amount"]),
                        bonus_amount=int(previous["bonus_amount"]),
                        streak=int(previous["streak"]),
                        streak_bonus_amount=int(previous["streak_bonus_amount"]),
                    )
                if amount > MAX_COIN_BALANCE - wallet.balance:
                    raise BalanceOverflow("This claim would exceed the wallet limit.")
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
                    f"claim_{claim_type}",
                    f"claim:{claim_type}:{period_start.isoformat()}",
                )
                return ClaimResult(
                    wallet=_wallet(row),
                    claim_type=claim_type,
                    period_start=period_start,
                    claimed=True,
                    base_amount=base_amount,
                    bonus_amount=bonus_amount,
                    streak=streak,
                    streak_bonus_amount=streak_bonus_amount,
                )

    async def award_daily_capped(
        self,
        user_id: int,
        amount: int,
        daily_cap: int,
        source: str,
        *,
        now: datetime | None = None,
        transaction: Any = None,
    ) -> int:
        """Credit up to the daily allowance, optionally inside a shared transaction."""

        # A caller holding locks must not acquire another connection to flush clicks.
        if transaction is None:
            await self._flush_click_rewards(int(user_id))
        if amount <= 0 or daily_cap <= 0:
            raise InvalidAmount("Reward amount and daily cap must be positive.")
        if not source:
            raise ValueError("Daily reward source cannot be empty")
        period_start = claim_period_start("daily", now)
        scope = self.pool.acquire() if transaction is None else nullcontext(transaction)
        async with scope as connection:
            async with connection.transaction():
                wallet = await self._locked_wallet(connection, int(user_id))
                row = await connection.fetchrow(
                    """
                    SELECT amount
                    FROM currency_daily_rewards
                    WHERE user_id = $1 AND source = $2 AND period_start = $3
                    """,
                    user_id,
                    source,
                    period_start,
                )
                already_awarded = int(row["amount"]) if row is not None else 0
                archived_amount = await connection.fetchval(
                    """SELECT COALESCE(SUM((r.before_data->>'amount')::bigint),0)
                       FROM privacy_deleted_rows r JOIN privacy_deletions d ON d.id=r.deletion_id
                       WHERE r.table_name='currency_daily_rewards' AND r.after_data IS NULL
                         AND d.expires_at>now()
                         AND r.before_data @> jsonb_build_object(
                             'user_id', $1::bigint, 'source', $2::text, 'period_start', $3::text)""",
                    user_id,
                    source,
                    period_start.isoformat(),
                )
                already_awarded += int(archived_amount)
                awarded = min(amount, max(daily_cap - already_awarded, 0))
                if awarded == 0:
                    return 0
                if awarded > MAX_COIN_BALANCE - wallet.balance:
                    raise BalanceOverflow("This reward would exceed the wallet limit.")
                await connection.execute(
                    """
                    INSERT INTO currency_daily_rewards(
                        user_id, source, period_start, amount
                    ) VALUES ($1, $2, $3, $4)
                    ON CONFLICT (user_id, source, period_start) DO UPDATE
                    SET amount = currency_daily_rewards.amount + EXCLUDED.amount,
                        updated_at = now()
                    """,
                    user_id,
                    source,
                    period_start,
                    awarded,
                )
                await connection.execute(
                    """
                    UPDATE currency_wallets
                    SET balance = balance + $2, updated_at = now()
                    WHERE user_id = $1
                    """,
                    user_id,
                    awarded,
                )
                await connection.execute(
                    """
                    INSERT INTO currency_transactions(user_id, amount, source)
                    VALUES ($1, $2, $3)
                    """,
                    user_id,
                    awarded,
                    f"game_reward:{source}",
                )
                return awarded
