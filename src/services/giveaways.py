"""Transactional giveaway state. Discord I/O always happens outside row locks."""

from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from services.economy.wallet import MAX_COIN_BALANCE, WalletService
from services.privacy.deletions import PRIVACY_LOCK

Row = dict[str, Any]
_SETTINGS = dict(
    host_role_id=None,
    dm_winners=False,
    claim_seconds=0,
    channel_id=None,
    log_channel_id=None,
)

# Counts and winners derive from the same records we lock and settle. In
# particular, leaving or erasing an entry cannot leave a stale counter behind.
_SELECT = """
    SELECT g.*, g.created_by AS host_id, s.entry_count,
           coalesce(s.winners,'{}') AS winners, coalesce(s.claimed,'{}') AS claimed,
           coalesce(s.announce,'{}') AS announce
    FROM giveaways g CROSS JOIN LATERAL (
        SELECT count(*) AS entry_count,
            array_agg(user_id ORDER BY draw_version,user_id)
                FILTER (WHERE state IN ('pending','claimed')) AS winners,
            array_agg(user_id ORDER BY draw_version,user_id)
                FILTER (WHERE state='claimed') AS claimed,
            array_agg(user_id ORDER BY draw_version,user_id)
                FILTER (WHERE state IN ('pending','claimed') AND NOT announced) AS announce
        FROM giveaway_entries WHERE giveaway_id=g.id
    ) s WHERE g.bot_id=$1
"""
_ID = " AND ($2::bigint IS NULL OR g.guild_id=$2) AND (g.id=$3 OR g.message_id=$3)"


class GiveawayError(ValueError):
    """An expected, user-facing giveaway validation error."""


def _cost(config: Row, count: int) -> int:
    coins = config.get("coins") or 0
    if not 1 <= count <= 20 or not 0 <= coins * count <= MAX_COIN_BALANCE:
        raise GiveawayError("Invalid prize amount or winner count.")
    if config.get("drop") and (count != 1 or (config.get("min_entries") or 0) > 1):
        raise GiveawayError("A drop is for the first eligible member only.")
    if coins and config.get("repeat_seconds"):
        raise GiveawayError("Coin giveaways must be funded individually.")
    return coins * count


async def _transfer(
    conn: Any, row: Row, user_id: int, amount: int, source: str
) -> None:
    """Ledger, locked wallet, escrow and entry changes share a single transaction."""
    wallet = await WalletService._locked_wallet(conn, user_id)
    if wallet.balance + amount < 0:
        raise GiveawayError(f"You need {-amount - wallet.balance:,} more Coins.")
    if wallet.balance + amount > MAX_COIN_BALANCE:
        raise GiveawayError("This would exceed the wallet limit.")
    await conn.execute(
        """UPDATE currency_wallets SET balance=balance+$2, updated_at=now()
           WHERE user_id=$1""",
        user_id,
        amount,
    )
    await conn.execute(
        """INSERT INTO currency_transactions(user_id,amount,source,reference_key)
           VALUES ($1,$2,$3,$4)""",
        user_id,
        amount,
        f"giveaway_{source}",
        f"giveaway:{row['id']}:{row['version']}:{source}",
    )


def _member_check(
    row: Row, member: Any, channel: Any, now: datetime
) -> tuple[int, str | None]:
    config = row["config"]
    if not member or member.guild.id != row["guild_id"] or member.bot:
        return 0, "Only members of this server can enter."
    if member.id == row["host_id"]:
        return 0, "Hosts can't enter their own giveaways."
    if (
        not channel
        or channel.id != row["channel_id"]
        or not channel.permissions_for(member).view_channel
    ):
        return 0, "You need access to the giveaway channel."
    if (days := config.get("min_account_days")) and (
        now - member.created_at
    ).days < days:
        return 0, f"Your Discord account must be at least {days} days old."
    if (days := config.get("min_member_days")) and (
        member.joined_at is None or (now - member.joined_at).days < days
    ):
        return 0, f"You must be in the server for at least {days} days."
    roles = {role.id for role in member.roles}
    if roles.intersection(config.get("excluded_roles", [])):
        return 0, "You have an excluded role."
    required = set(config.get("required_roles", []))
    if required:
        if config.get("require_all") and not required <= roles:
            return 0, "You need all the required roles."
        if not roles.intersection(required):
            return 0, "You need one of the required roles."
    bonus = config.get("bonus_roles", {})
    return 1 + sum(bonus.get(str(role), 0) for role in roles), None


def _draw(weights: dict[int, int], count: int) -> list[int]:
    """Integer tickets without replacement, without allocating a list of tickets."""
    winners = []
    total = sum(weights.values())
    for _ in range(min(count, len(weights))):
        ticket = secrets.randbelow(total)
        for user_id, weight in weights.items():
            ticket -= weight
            if ticket < 0:
                winners.append(user_id)
                total -= weights.pop(user_id)
                break
    return winners


class GiveawayStore:
    def __init__(self, bot: Any):
        self.bot = bot
        self.pool = bot.pool

    @property
    def bot_id(self) -> int:
        return self.bot.user.id

    @asynccontextmanager
    async def lock(self, giveaway_id: int):
        """Short renewable-by-retry lease around external Discord side effects."""
        until = await self.pool.fetchval(
            """UPDATE giveaways SET lease_until=clock_timestamp()+interval '2 minutes'
               WHERE bot_id=$1 AND id=$2 AND (lease_until IS NULL OR lease_until<now())
               RETURNING lease_until""",
            self.bot_id,
            giveaway_id,
        )
        try:
            yield until is not None
        finally:
            if until:
                await self.pool.execute(
                    "UPDATE giveaways SET lease_until=NULL WHERE bot_id=$1 AND id=$2 AND lease_until=$3",
                    self.bot_id,
                    giveaway_id,
                    until,
                )

    @asynccontextmanager
    async def _transaction(self):
        async with self.pool.acquire() as conn, conn.transaction():
            # Erasure locks wallets first and cascades to entries. Never interleave
            # that operation with a draw or accidentally recreate a deleted wallet.
            await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", PRIVACY_LOCK)
            yield conn

    @staticmethod
    async def _guild_lock(conn: Any, guild_id: int):
        # Serialize capacity checks and draws across a server. Two concurrent
        # "exclude previous winners" draws must see each other's results.
        await conn.execute("SELECT pg_advisory_xact_lock($1)", -guild_id)

    @asynccontextmanager
    async def _locked(self, guild_id: int, giveaway_id: int):
        async with self._transaction() as conn:
            # Load entries *after* obtaining the lock: a statement snapshot from
            # before a competing join committed would miss it even after waiting.
            await conn.fetchval(
                "SELECT g.id FROM giveaways g WHERE g.bot_id=$1" + _ID + " FOR UPDATE",
                self.bot_id,
                guild_id,
                giveaway_id,
            )
            row = await self._get(conn, guild_id, giveaway_id)
            yield conn, row

    async def _get(self, db: Any, guild_id: int | None, giveaway_id: int) -> Row:
        row = await db.fetchrow(_SELECT + _ID, self.bot_id, guild_id, giveaway_id)
        if not row:
            raise GiveawayError("Giveaway not found.")
        return dict(row)

    async def get(self, guild_id: int | None, giveaway_id: int) -> Row:
        return await self._get(self.pool, guild_id, giveaway_id)

    async def _rows(self, where: str, *args: Any) -> list[Row]:
        rows = await self.pool.fetch(_SELECT + where, self.bot_id, *args)
        return [dict(row) for row in rows]

    async def listing(
        self, guild_id: int, *, active: bool | None = True, limit: int = 25
    ) -> list[Row]:
        return await self._rows(
            """ AND g.guild_id=$2 AND ($3::boolean IS NULL OR (g.status IN ('active','scheduled'))=$3)
                ORDER BY g.id DESC LIMIT $4""",
            guild_id,
            active,
            limit,
        )

    async def mine(self, user_id: int, limit: int = 100) -> list[Row]:
        return await self._rows(
            """ AND (g.created_by=$2 OR EXISTS(SELECT FROM giveaway_entries e
                 WHERE e.giveaway_id=g.id AND e.user_id=$2)) ORDER BY g.id DESC LIMIT $3""",
            user_id,
            limit,
        )

    async def due(self) -> list[Row]:
        return await self._rows(
            """ AND ((g.status='scheduled' AND g.starts_at<=now()) OR
                (g.status='active' AND g.ends_at<=now()) OR g.claim_until<=now())
                AND (g.lease_until IS NULL OR g.lease_until<=now())
                ORDER BY g.id"""
        )

    async def pending(self) -> list[Row]:
        return await self._rows(" AND g.pending ORDER BY g.id")

    async def notified(self, guild_id: int, giveaway_id: int, version: int):
        # A late acknowledgement must never clear a newer draw's work.
        async with self._transaction() as conn:
            await conn.execute(
                """UPDATE giveaways SET pending=false
                   WHERE bot_id=$1 AND guild_id=$2 AND id=$3 AND version=$4""",
                self.bot_id,
                guild_id,
                giveaway_id,
                version,
            )
            await conn.execute(
                """UPDATE giveaway_entries e SET announced=true FROM giveaways g
                   WHERE e.giveaway_id=g.id AND g.bot_id=$1 AND g.guild_id=$2
                     AND g.id=$3 AND e.draw_version<=$4 AND NOT e.announced""",
                self.bot_id,
                guild_id,
                giveaway_id,
                version,
            )

    async def entries(self, guild_id: int, giveaway_id: int) -> list[Row]:
        rows = await self.pool.fetch(
            """SELECT e.user_id, e.weight, e.entered_at FROM giveaway_entries e
               JOIN giveaways g ON e.giveaway_id=g.id WHERE g.bot_id=$1"""
            + _ID
            + " ORDER BY e.entered_at,e.user_id",
            self.bot_id,
            guild_id,
            giveaway_id,
        )
        return [dict(row) for row in rows]

    async def host_roles(self):
        return await self.pool.fetch(
            """SELECT guild_id, host_role_id FROM giveaway_settings
               WHERE bot_id=$1 AND host_role_id IS NOT NULL""",
            self.bot_id,
        )

    async def settings(self, guild_id: int) -> Row:
        row = await self.pool.fetchrow(
            "SELECT * FROM giveaway_settings WHERE bot_id=$1 AND guild_id=$2",
            self.bot_id,
            guild_id,
        )
        return {key: row[key] for key in _SETTINGS} if row else _SETTINGS.copy()

    async def configure(self, guild_id: int, **fields: Any) -> Row:
        if not fields or not fields.keys() <= _SETTINGS.keys():
            raise GiveawayError("Choose a giveaway setting to change.")
        # Keys are allowlisted above. Update only supplied fields, including
        # explicit NULLs used to remove a default channel or role.
        params = ",".join(f"${i}" for i in range(3, len(fields) + 3))
        sets = ",".join(f"{key}=EXCLUDED.{key}" for key in fields)
        row = await self.pool.fetchrow(
            f"""INSERT INTO giveaway_settings(bot_id,guild_id,{",".join(fields)})
                VALUES ($1,$2,{params}) ON CONFLICT (bot_id,guild_id)
                DO UPDATE SET {sets} RETURNING *""",
            self.bot_id,
            guild_id,
            *fields.values(),
        )
        return {key: row[key] for key in _SETTINGS}

    async def templates(self, guild_id: int) -> dict[str, Row]:
        rows = await self.pool.fetch(
            "SELECT name,data FROM giveaway_templates WHERE bot_id=$1 AND guild_id=$2 ORDER BY name",
            self.bot_id,
            guild_id,
        )
        return {row["name"]: row["data"] for row in rows}

    async def save_template(self, guild_id: int, name: str, host_id: int, data: Row):
        if not 1 <= len(name.strip()) <= 64:
            raise GiveawayError("Use 1 to 64 characters for the template name.")
        async with self._transaction() as conn:
            await self._guild_lock(conn, guild_id)
            if await conn.fetchval(
                """SELECT count(*)>=50 FROM giveaway_templates
                   WHERE bot_id=$1 AND guild_id=$2 AND name<>$3""",
                self.bot_id,
                guild_id,
                name,
            ):
                raise GiveawayError("This server already has 50 giveaway templates.")
            await conn.execute(
                """INSERT INTO giveaway_templates(bot_id,guild_id,name,created_by,data)
                   VALUES ($1,$2,$3,$4,$5) ON CONFLICT (bot_id,guild_id,name)
                   DO UPDATE SET created_by=$4,data=$5""",
                self.bot_id,
                guild_id,
                name,
                host_id,
                data,
            )

    async def delete_template(self, guild_id: int, name: str):
        result = await self.pool.execute(
            "DELETE FROM giveaway_templates WHERE bot_id=$1 AND guild_id=$2 AND name=$3",
            self.bot_id,
            guild_id,
            name,
        )
        if result == "DELETE 0":
            raise GiveawayError("Template not found.")

    @staticmethod
    async def _log(
        conn: Any, row: Row, action: str, actor: int | None, target: int | None = None
    ):
        await conn.execute(
            """INSERT INTO giveaway_actions(giveaway_id,guild_id,action,actor_id,target_id)
               VALUES ($1,$2,$3,$4,$5)""",
            row["id"],
            row["guild_id"],
            action,
            actor,
            target,
        )

    async def _save(
        self,
        conn: Any,
        row: Row,
        event: str,
        actor: int | None,
        target: int | None = None,
    ) -> Row:
        await conn.execute(
            """UPDATE giveaways SET status=$2, message_id=$3, escrow=$4, claim_until=$5, retries=$6,
                   version=version+1,event=$7,pending=($3::bigint IS NOT NULL AND $7<>'activated')
               WHERE id=$1""",
            row["id"],
            row["status"],
            row["message_id"],
            row["escrow"],
            row["claim_until"],
            row["retries"],
            event,
        )
        await self._log(conn, row, event, actor, target)
        return await self._get(conn, row["guild_id"], row["id"])

    async def _fund(self, conn: Any, row: Row, cost: int):
        delta = row["escrow"] - cost
        if delta < 0 and await conn.fetchval(
            "SELECT NOT currency_tracking_enabled FROM user_settings WHERE user_id=$1",
            row["host_id"],
        ):
            raise GiveawayError(
                "Enable currency in Fishie settings before funding a giveaway."
            )
        if delta:
            await _transfer(
                conn, row, row["host_id"], delta, "fund" if delta < 0 else "refund"
            )
            row["escrow"] = cost

    async def _insert(
        self,
        conn: Any,
        guild_id: int,
        channel_id: int,
        host_id: int,
        prize: str,
        starts_at: datetime,
        ends_at: datetime,
        winner_count: int,
        description: str,
        image_url: str,
        config: Row,
    ) -> Row:
        cost = _cost(config, winner_count)
        if ends_at <= max(starts_at, datetime.now(UTC)):
            raise GiveawayError("Choose a future end time after the giveaway starts.")
        giveaway_id = await conn.fetchval(
            """INSERT INTO giveaways(bot_id,guild_id,channel_id,created_by,prize,starts_at,
                      ends_at,winner_count,description,image_url,config)
               VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) RETURNING id""",
            self.bot_id,
            guild_id,
            channel_id,
            host_id,
            prize,
            starts_at,
            ends_at,
            winner_count,
            description,
            image_url,
            config,
        )
        row = await self._get(conn, guild_id, giveaway_id)
        if cost:
            await self._fund(conn, row | {"version": 0}, cost)
            row["escrow"] = cost
            await conn.execute(
                "UPDATE giveaways SET escrow=$2 WHERE id=$1", giveaway_id, cost
            )
        await self._log(conn, row, "created", host_id)
        return row

    async def create(
        self,
        guild_id: int,
        channel_id: int,
        host_id: int,
        prize: str,
        starts_at: datetime,
        ends_at: datetime,
        winner_count: int,
        description: str,
        image_url: str,
        config: Row,
    ) -> Row:
        if config.get("coins"):
            await self.bot.currency._flush_click_rewards(host_id)
        async with self._transaction() as conn:
            # Recurrences reuse the finishing round's slot in the same transaction.
            await self._guild_lock(conn, guild_id)
            if await conn.fetchval(
                """SELECT count(*)>=50 FROM giveaways WHERE bot_id=$1 AND guild_id=$2
                   AND status IN ('scheduled','active')""",
                self.bot_id,
                guild_id,
            ):
                raise GiveawayError(
                    "This server already has 50 open or scheduled giveaways."
                )
            return await self._insert(
                conn,
                guild_id,
                channel_id,
                host_id,
                prize,
                starts_at,
                ends_at,
                winner_count,
                description,
                image_url,
                config,
            )

    async def edit(
        self, guild_id: int, giveaway_id: int, actor_id: int, **fields: Any
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if row["status"] not in ("scheduled", "active") or row[
                "ends_at"
            ] <= datetime.now(UTC):
                raise GiveawayError("This giveaway is closed.")
            allowed = {"prize", "description", "image_url", "ends_at"}
            if row["status"] == "scheduled":
                if row["lease_until"] and row["lease_until"] > datetime.now(UTC):
                    raise GiveawayError("This giveaway is being published.")
                allowed.update(("channel_id", "starts_at", "winner_count", "config"))
            if any(row.get(k) != v for k, v in fields.items() if k not in allowed):
                raise GiveawayError(
                    "You can't change these rules after the giveaway starts."
                )
            row.update({k: v for k, v in fields.items() if k in allowed})
            if row["ends_at"] <= max(row["starts_at"], datetime.now(UTC)):
                raise GiveawayError(
                    "Choose a future end time after the giveaway starts."
                )
            await self._fund(conn, row, _cost(row["config"], row["winner_count"]))
            await conn.execute(
                """UPDATE giveaways SET channel_id=$2,prize=$3,description=$4,image_url=$5,
                     starts_at=$6,ends_at=$7,winner_count=$8,config=$9 WHERE id=$1""",
                row["id"],
                row["channel_id"],
                row["prize"],
                row["description"],
                row["image_url"],
                row["starts_at"],
                row["ends_at"],
                row["winner_count"],
                row["config"],
            )
            return await self._save(conn, row, "edited", actor_id)

    async def activate(self, guild_id: int, giveaway_id: int, message_id: int) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if (
                row["status"] != "scheduled"
                or not row["starts_at"] <= datetime.now(UTC) < row["ends_at"]
            ):
                raise GiveawayError("This giveaway isn't scheduled to start now.")
            row.update(status="active", message_id=message_id)
            return await self._save(conn, row, "activated", None)

    async def cancel(
        self, guild_id: int, giveaway_id: int, actor_id: int | None
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if row["status"] not in ("scheduled", "active"):
                raise GiveawayError("This giveaway is already closed.")
            row["status"] = "cancelled"
            await self._fund(conn, row, 0)
            return await self._save(conn, row, "cancelled", actor_id)

    @staticmethod
    async def _checks(db: Any, row: Row, user_id: int | None = None):
        """Batch persisted eligibility for a draw, or inspect a single member."""
        return await db.fetch(
            """WITH candidates AS (
                 SELECT user_id FROM giveaway_entries
                 WHERE giveaway_id=$1 AND state='entered' AND $2::bigint IS NULL
                 UNION ALL SELECT $2 WHERE $2 IS NOT NULL
               )
               SELECT c.user_id, e.weight, coalesce(x.xp,0) AS xp,
                   coalesce(s.currency_tracking_enabled,true) AS currency,
                   $3::boolean AND EXISTS(
                     SELECT FROM giveaway_entries prior JOIN giveaways g ON g.id=prior.giveaway_id
                     WHERE prior.user_id=c.user_id AND prior.guild_id=$4 AND g.bot_id=$5
                       AND prior.giveaway_id<>$1 AND prior.state IN ('pending','claimed')
                   ) AS won
               FROM candidates c LEFT JOIN giveaway_entries e
                   ON c.user_id=e.user_id AND e.giveaway_id=$1
               LEFT JOIN message_xp x ON x.user_id=c.user_id
               LEFT JOIN user_settings s ON s.user_id=c.user_id""",
            row["id"],
            user_id,
            bool(row["config"].get("exclude_previous")),
            row["guild_id"],
            row["bot_id"],
        )

    @staticmethod
    def _reason(row: Row, checks: Any) -> str | None:
        if checks["won"]:
            return "Previous winners can't enter this giveaway."
        if row["config"].get("coins") and not checks["currency"]:
            return "Enable currency in Fishie settings to receive Coins."
        if (minimum := row["config"].get("min_xp")) and checks["xp"] < minimum:
            return f"You need at least {minimum:,} Fishie XP."
        return None

    @staticmethod
    def _closed(row: Row) -> bool:
        return row["status"] != "active" or datetime.now(UTC) >= row["ends_at"]

    async def _participation(self, db: Any, row: Row, member: Any, channel: Any) -> Row:
        (checks,) = await self._checks(db, row, member.id)
        weight, reason = _member_check(row, member, channel, datetime.now(UTC))
        reason = reason or self._reason(row, checks)
        entered = checks["weight"] is not None
        maximum = row["config"].get("max_entries")
        if self._closed(row):
            reason = "This giveaway isn't accepting entries."
        elif not entered and maximum and row["entry_count"] >= maximum:
            reason = "This giveaway is full."
        return dict(entered=entered, entries=weight, reason=reason)

    async def participation(self, row: Row, member: Any, channel: Any) -> Row:
        return await self._participation(self.pool, row, member, channel)

    async def enter(
        self, guild_id: int, giveaway_id: int, member: Any, channel: Any
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if row["config"].get("drop"):
                await self._guild_lock(conn, guild_id)
            info = await self._participation(conn, row, member, channel)
            if info["reason"]:
                raise GiveawayError(info["reason"])
            if info["entered"]:
                raise GiveawayError("You've already entered.")
            await conn.execute(
                """INSERT INTO giveaway_entries(giveaway_id,guild_id,user_id,weight)
                   VALUES ($1,$2,$3,$4)""",
                row["id"],
                guild_id,
                member.id,
                info["entries"],
            )
            if row["config"].get("drop"):
                await self._log(conn, row, "entered", member.id)
                return await self._end(conn, row, None, [member.id])
            return await self._save(conn, row, "entered", member.id)

    async def leave(self, guild_id: int, giveaway_id: int, user_id: int) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if self._closed(row):
                raise GiveawayError("This giveaway isn't accepting entries.")
            result = await conn.execute(
                "DELETE FROM giveaway_entries WHERE giveaway_id=$1 AND user_id=$2 AND state='entered'",
                row["id"],
                user_id,
            )
            if result == "DELETE 0":
                raise GiveawayError("You haven't entered this giveaway.")
            return await self._save(conn, row, "left", user_id)

    async def _pick(
        self, conn: Any, row: Row, channel: Any, count: int, minimum: int = 0
    ) -> list[int]:
        if channel.guild.id != row["guild_id"] or channel.id != row["channel_id"]:
            raise GiveawayError("This isn't the giveaway channel.")
        await self._guild_lock(conn, row["guild_id"])
        now = datetime.now(UTC)
        weights = {}
        for record in await self._checks(conn, row):
            if self._reason(row, record):
                continue
            member = channel.guild.get_member(record["user_id"])
            weight, reason = _member_check(row, member, channel, now)
            if not reason:
                weights[record["user_id"]] = weight
        if len(weights) < minimum:
            return []
        return _draw(weights, count)

    async def _award(self, conn: Any, row: Row, payouts: list[int]):
        """Release only unallocated slots; keep pending claims fully reserved."""
        pending = await conn.fetchval(
            "SELECT count(*) FROM giveaway_entries WHERE giveaway_id=$1 AND state='pending'",
            row["id"],
        )
        if not pending:
            row["claim_until"] = None
        cfg = row["config"]
        if coins := cfg.get("coins"):
            remainder = row["escrow"] - coins * (pending + len(payouts))
            if remainder < 0:
                raise GiveawayError("This giveaway has no remaining funds.")
            # Same global wallet ordering as peer-to-peer transfers.
            credits = {user_id: coins for user_id in payouts}
            if remainder:
                credits[row["host_id"]] = remainder
            for user_id, value in sorted(credits.items()):
                refund = user_id == row["host_id"]
                await _transfer(
                    conn, row, user_id, value, "refund" if refund else "payout"
                )
            row["escrow"] = coins * pending
        if (role := cfg.get("winner_role_id")) and payouts:
            await conn.executemany(
                """INSERT INTO giveaway_roles AS r(bot_id,guild_id,user_id,role_id,giveaway_id,seconds)
                   VALUES ($1,$2,$3,$4,$5,$6)
                   ON CONFLICT (bot_id,guild_id,user_id,role_id) DO UPDATE SET
                     giveaway_id=$5,
                     seconds=CASE WHEN $6=0 OR r.seconds=0 THEN 0
                                  ELSE greatest(r.seconds,$6) END,
                     remove_at=CASE WHEN r.remove_at IS NOT NULL AND $6<>0
                                  THEN greatest(r.remove_at,now()+$6*interval '1 second') END""",
                [
                    (
                        self.bot_id,
                        row["guild_id"],
                        user_id,
                        role,
                        row["id"],
                        cfg.get("role_seconds") or 0,
                    )
                    for user_id in sorted(payouts)
                ],
            )

    async def history(self, guild_id: int, giveaway_id: int) -> list[Row]:
        rows = await self.pool.fetch(
            """SELECT a.actor_id,a.target_id,a.action,a.created_at FROM giveaway_actions a
               JOIN giveaways g ON a.giveaway_id=g.id WHERE g.bot_id=$1"""
            + _ID
            + " ORDER BY a.id DESC LIMIT 100",
            self.bot_id,
            guild_id,
            giveaway_id,
        )
        return [dict(row) for row in rows]

    async def _select(self, conn: Any, row: Row, selected: list[int]):
        seconds = row["config"].get("claim_seconds")
        if selected:
            await conn.execute(
                """UPDATE giveaway_entries SET state=$3, draw_version=$4
                   WHERE giveaway_id=$1 AND user_id=ANY($2::bigint[]) AND state='entered'""",
                row["id"],
                selected,
                "pending" if seconds else "claimed",
                row["version"] + 1,
            )
            if seconds:
                row["claim_until"] = datetime.now(UTC) + timedelta(seconds=seconds)
            for user_id in selected:
                await self._log(conn, row, "selected", None, user_id)
        await self._award(conn, row, [] if seconds else selected)

    async def _end(
        self, conn: Any, row: Row, actor_id: int | None, selected: list[int]
    ) -> Row:
        row["status"] = "ended"
        await self._select(conn, row, selected)
        if repeat := row["config"].get("repeat_seconds"):
            # Skip missed occurrences, preserving the original cadence.
            interval = timedelta(seconds=repeat)
            # A duration equal to its interval should restart immediately,
            # including when the worker wakes a few seconds after the end.
            elapsed = datetime.now(UTC) - row["ends_at"]
            offset = interval * max(1, elapsed // interval + 1)
            await self._insert(
                conn,
                row["guild_id"],
                row["channel_id"],
                row["host_id"],
                row["prize"],
                row["starts_at"] + offset,
                row["ends_at"] + offset,
                row["winner_count"],
                row["description"],
                row["image_url"],
                row["config"],
            )
        return await self._save(conn, row, "ended", actor_id)

    async def finish(
        self, guild_id: int, giveaway_id: int, actor_id: int | None, channel: Any
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if row["status"] != "active" or (
                actor_id in (None, self.bot_id) and row["ends_at"] > datetime.now(UTC)
            ):
                raise GiveawayError("This giveaway isn't ready to end.")
            selected = await self._pick(
                conn,
                row,
                channel,
                row["winner_count"],
                row["config"].get("min_entries") or 0,
            )
            return await self._end(conn, row, actor_id, selected)

    async def claim(
        self, guild_id: int, giveaway_id: int, member: Any, channel: Any
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if member.id in row["claimed"]:
                raise GiveawayError("You've already claimed this prize.")
            if member.id not in row["winners"]:
                raise GiveawayError("Only a selected winner can claim this prize.")
            now = datetime.now(UTC)
            if not row["claim_until"] or now >= row["claim_until"]:
                raise GiveawayError("The claim deadline has passed.")
            (checks,) = await self._checks(conn, row, member.id)
            _, reason = _member_check(row, member, channel, now)
            if reason := reason or self._reason(row, checks):
                raise GiveawayError(reason)
            await conn.execute(
                "UPDATE giveaway_entries SET state='claimed' WHERE giveaway_id=$1 AND user_id=$2",
                row["id"],
                member.id,
            )
            await self._award(conn, row, [member.id])
            return await self._save(conn, row, "claimed", member.id)

    async def _replace(
        self,
        conn: Any,
        row: Row,
        channel: Any,
        targets: list[int],
        actor_id: int | None,
        user_id: int | None,
    ) -> Row:
        automatic = actor_id is None
        replacements = []
        if channel and (not automatic or row["retries"] < 3):
            replacements = await self._pick(conn, row, channel, len(targets))
        if not automatic and len(replacements) < len(targets):
            raise GiveawayError("Not enough other eligible entrants to reroll.")
        if automatic and replacements:
            row["retries"] += 1
        await conn.execute(
            """UPDATE giveaway_entries SET state='retired'
               WHERE giveaway_id=$1 AND user_id=ANY($2::bigint[])""",
            row["id"],
            targets,
        )
        await self._select(conn, row, replacements)
        return await self._save(
            conn, row, "expired" if automatic else "rerolled", actor_id, user_id
        )

    async def reroll(
        self,
        guild_id: int,
        giveaway_id: int,
        actor_id: int,
        channel: Any,
        user_id: int | None = None,
    ) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if row["status"] != "ended" or (user_id and user_id not in row["winners"]):
                raise GiveawayError("Choose a winner of an ended giveaway.")
            if row["claim_until"] and row["claim_until"] <= datetime.now(UTC):
                raise GiveawayError("Wait for the expired claims to be settled.")
            cfg = row["config"]
            protected = (
                cfg.get("claim_seconds")
                or cfg.get("coins")
                or cfg.get("winner_role_id")
            )
            targets = [
                u
                for u in row["winners"]
                if (not user_id or user_id == u)
                and not (protected and u in row["claimed"])
            ]
            if not targets:
                raise GiveawayError("No outstanding prizes to reroll.")
            return await self._replace(conn, row, channel, targets, actor_id, user_id)

    async def expire(self, guild_id: int, giveaway_id: int, channel: Any) -> Row:
        async with self._locked(guild_id, giveaway_id) as (conn, row):
            if not row["claim_until"] or row["claim_until"] > datetime.now(UTC):
                raise GiveawayError("No expired claims.")
            targets = [u for u in row["winners"] if u not in row["claimed"]]
            return await self._replace(conn, row, channel, targets, None, None)

    async def role_jobs(self) -> list[Row]:
        rows = await self.pool.fetch(
            """SELECT giveaway_id,guild_id,user_id,role_id,granted_at IS NOT NULL AS remove
               FROM giveaway_roles WHERE bot_id=$1 AND (granted_at IS NULL OR remove_at<=now())
               ORDER BY giveaway_id,user_id""",
            self.bot_id,
        )
        return [dict(row) for row in rows]

    async def role_pending(self, job: Row) -> bool:
        return await self.pool.fetchval(
            """SELECT EXISTS(SELECT FROM giveaway_roles WHERE bot_id=$1 AND giveaway_id=$2
                   AND user_id=$3 AND (granted_at IS NOT NULL)=$4
                   AND (granted_at IS NULL OR remove_at<=now()))""",
            self.bot_id,
            job["giveaway_id"],
            job["user_id"],
            job["remove"],
        )

    async def role_done(self, giveaway_id: int, user_id: int, *, granted: bool):
        await self.pool.execute(
            """UPDATE giveaway_roles SET granted_at=now(),
                 remove_at=CASE WHEN seconds>0 THEN now()+seconds*interval '1 second' END
               WHERE bot_id=$1 AND giveaway_id=$2 AND user_id=$3 AND granted_at IS NULL"""
            if granted
            else """DELETE FROM giveaway_roles WHERE bot_id=$1 AND giveaway_id=$2 AND user_id=$3
               AND (granted_at IS NULL OR remove_at<=now())""",
            self.bot_id,
            giveaway_id,
            user_id,
        )


async def close_erased_giveaways(
    conn: Any, *, user_id: int | None = None, guild_id: int | None = None
):
    """Cancel live work before archiving the host or server.

    Call only inside a full-account deletion transaction (exclusive PRIVACY_LOCK).
    Refunds and cancellations are final: restoring the archive must neither debit
    a host a second time nor reopen a settled prize, a ping or a recurring job.
    """
    batch = await conn.fetchval("SELECT current_setting('fishie.deletion_id',true)")
    await conn.execute("SELECT set_config('fishie.deletion_id','',true)")
    rows = await conn.fetch(
        """SELECT id,version,created_by AS host_id,escrow FROM giveaways
           WHERE (created_by=$1 OR guild_id=$2)
             AND (status IN ('scheduled','active') OR claim_until IS NOT NULL)
           ORDER BY created_by,id FOR UPDATE""",
        user_id,
        guild_id,
    )
    for row in rows:
        if row["escrow"]:
            await _transfer(conn, dict(row), row["host_id"], row["escrow"], "refund")
    if rows:
        await conn.execute(
            """UPDATE giveaways SET status='cancelled',escrow=0,claim_until=NULL,
                   pending=false,event='cancelled',version=version+1
               WHERE id=ANY($1::bigint[])""",
            [row["id"] for row in rows],
        )
    await conn.execute("SELECT set_config('fishie.deletion_id',$1,true)", batch or "")
    if user_id:
        await conn.execute(
            """DELETE FROM giveaway_roles r USING giveaways g
               WHERE r.giveaway_id=g.id AND g.created_by=$1 AND r.remove_at IS NULL""",
            user_id,
        )
        # Keep a non-identifying tombstone only when needed to revoke a timed
        # role already granted to another member. Do not retain the host's text.
        await conn.execute(
            """UPDATE giveaways g SET created_by=bot_id,prize='Deleted giveaway',
                    config='{}',description=NULL,image_url=NULL,status='cancelled',pending=false
               WHERE created_by=$1 AND EXISTS(SELECT FROM giveaway_roles r
                 WHERE r.giveaway_id=g.id AND r.remove_at IS NOT NULL AND r.user_id<>$1)""",
            user_id,
        )
        await conn.execute("DELETE FROM giveaways WHERE created_by=$1", user_id)
