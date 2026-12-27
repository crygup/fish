"""Shared daily progress and approved redemptions for an active pet pairing."""

from __future__ import annotations

import random
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg
import discord
from discord.ext import commands

from services.economy.wallet import BalanceOverflow

if TYPE_CHECKING:
    from core import Fishie

ACTIVITIES = {
    "walk": ("walked_on", 25),
    "feed": ("fed_on", 15),
    "cuddle": ("cuddled_on", 10),
}
WALK_COINS = 75
TITLES = {
    1: "New Friends",
    5: "Getting Comfortable",
    10: "Loyal Companion",
    15: "Best Buddies",
    20: "Inseparable",
    25: "Partners in Crime",
    30: "Devoted",
    40: "Unbreakable",
    50: "Soulbound",
    75: "Eternal Companions",
    100: "Forever Together",
}
ROUTES = {
    "Park": ("🌳", 1, "an old tennis ball", "a family of ducklings"),
    "Beach": ("🏖️", 1, "a spiral seashell", "a tiny sand crab"),
    "City": ("🏙️", 1, "a street musician", "a bakery with a long line"),
    "Meadow": ("🌼", 1, "a field of daisies", "a butterfly with blue wings"),
    "Snowfield": ("❄️", 1, "tiny tracks in the snow", "a half-finished snowman"),
    "Forest": ("🌲", 10, "a ring of mushrooms", "a hidden waterfall"),
    "Mountains": ("🏔️", 30, "a sparkling crystal", "a lookout above the clouds"),
}


def bond(xp: int) -> tuple[int, str, int, int]:
    """Level, milestone title, current progress and cost of the next level."""
    level = 1
    needed = 50
    while level < 100 and xp >= needed:
        xp -= needed
        level += 1
        needed += 5
    title = TITLES[max(start for start in TITLES if start <= level)]
    return level, title, xp, needed


def last_active(pair: asyncpg.Record) -> date:
    return max(pair[col] or date.min for col, _ in ACTIVITIES.values())


def pending_walk(pair: asyncpg.Record, today: date) -> bool:
    started = pair["walk_started_at"]
    return bool(started and started >= pair["created_at"] and started.date() == today)


async def locked_pair(conn: Any, pair: asyncpg.Record) -> asyncpg.Record:
    # created_at changes on reunion, so an old button cannot act on a new pairing.
    row = await conn.fetchrow(
        """SELECT * FROM social_pets WHERE id=$1 AND created_at=$2
           AND ended_at IS NULL FOR UPDATE""",
        pair["id"],
        pair["created_at"],
    )
    if not row:
        raise commands.BadArgument("That pairing has ended.")
    return row


async def start_walk(
    bot: Fishie, pair: asyncpg.Record, user_id: int, route: str
) -> asyncpg.Record:
    async with bot.pool.acquire() as conn, conn.transaction():
        current = await locked_pair(conn, pair)
        now = discord.utils.utcnow()
        if user_id not in (current["requester_id"], current["recipient_id"]):
            raise commands.BadArgument("This is not your walk.")
        if pending_walk(current, now.date()):
            raise commands.BadArgument(
                "There's already a walk in progress. Open your walk to continue."
            )
        if route not in ROUTES or bond(current["bond_xp"])[0] < ROUTES[route][1]:
            raise commands.BadArgument("You haven't unlocked this route yet.")
        started = await conn.fetchrow(
            """UPDATE social_pets SET walk_started_by=$2, walk_started_at=$3,
                      walk_route=$4, walk_event=$5 WHERE id=$1 RETURNING *""",
            pair["id"],
            user_id,
            now,
            route,
            random.randrange(2),
        )
        if started is None:
            raise commands.BadArgument("That pairing has ended.")
        return started


async def complete(
    bot: Fishie, pair: asyncpg.Record, action: str, user_id: int, day: date
) -> str:
    """Commit activity, streak and both wallet credits together."""
    column, xp = ACTIVITIES[action]
    async with bot.pool.acquire() as conn, conn.transaction():
        current = await locked_pair(conn, pair)
        now = discord.utils.utcnow()
        if now.date() != day:
            raise commands.BadArgument(
                "A new day has started. Open your pet profile again."
            )
        members = (current["requester_id"], current["recipient_id"])
        if user_id not in members or (action == "feed" and user_id != members[0]):
            raise commands.BadArgument("Only the owner can feed their pet.")
        if action == "walk":
            if (
                not pending_walk(current, day)
                or current["walk_started_at"] != pair["walk_started_at"]
                or user_id == current["walk_started_by"]
            ):
                raise commands.BadArgument("This walk isn't waiting for you anymore.")
            await conn.execute(
                """UPDATE social_pets SET walk_started_at=NULL, walk_started_by=NULL,
                   walk_route=NULL, walk_event=NULL WHERE id=$1""",
                pair["id"],
            )
        if current[column] == day:
            if action == "walk":
                return "Just for fun · Today's walk rewards were already claimed."
            raise commands.BadArgument("You've already done this together today.")

        yesterday = day - timedelta(days=1)
        last = last_active(current)
        streak = current["daily_streak"] if last >= yesterday else 0
        streak += int(last != day)
        previous = current["bond_xp"]
        await conn.execute(
            f"""UPDATE social_pets SET {column}=$2, bond_xp=bond_xp+$3, daily_streak=$4
                WHERE id=$1""",
            pair["id"],
            day,
            xp,
            streak,
        )
        lines = [f"💗 **+{xp} Bond XP** · {streak:,} day streak"]
        if action == "walk":
            walk_streak = 1 + (
                current["walk_streak"] if current["walked_on"] == yesterday else 0
            )
            await conn.execute(
                "UPDATE social_pets SET walks=walks+1, walk_streak=$2 WHERE id=$1",
                pair["id"],
                walk_streak,
            )
            for member in sorted(members):
                try:
                    amount = await bot.currency.award_daily_capped(
                        member,
                        WALK_COINS,
                        WALK_COINS,
                        "pet_walk",
                        now=now,
                        transaction=conn,
                    )
                except BalanceOverflow:
                    lines.append(f"<@{member}> · Wallet full")
                else:
                    lines.append(
                        f"<@{member}> · +{amount} Coins"
                        if amount
                        else f"<@{member}> · Daily Coins already claimed"
                    )
            lines.append(
                f"🐾 {walk_streak:,} day walk streak · {current['walks'] + 1:,} rewarded walks"
            )
        level, title, _, _ = bond(previous + xp)
        if level > bond(previous)[0]:
            lines.append(f"**Level up!** Bond level {level} · {title}")
            for route, (icon, required, *_) in ROUTES.items():
                if required == level:
                    lines.append(f"{icon} {route} walks unlocked!")
        return "\n".join(lines)


async def rewards(bot: Fishie, pair_id: int) -> list[asyncpg.Record]:
    return await bot.pool.fetch(
        """SELECT id, cost, name FROM social_pet_rewards
           WHERE pair_id=$1 ORDER BY cost, id""",
        pair_id,
    )


def find_reward(rows: list[asyncpg.Record], query: str) -> asyncpg.Record:
    key = query.strip().casefold()
    for row in rows:
        if key in (str(row["id"]), f"#{row['id']}", row["name"].casefold()):
            return row
    raise commands.BadArgument("Choose one of your rewards by name or ID.")


async def change_reward(
    bot: Fishie, pair: asyncpg.Record, user_id: int, name: str, cost: int | None
) -> str:
    async with bot.pool.acquire() as conn, conn.transaction():
        current = await locked_pair(conn, pair)
        if current["requester_id"] != user_id:
            raise commands.BadArgument("Only the owner can manage rewards.")
        rows = await conn.fetch(
            "SELECT id, name FROM social_pet_rewards WHERE pair_id=$1", pair["id"]
        )
        if cost is None:
            row = find_reward(rows, name)
            await conn.execute("DELETE FROM social_pet_rewards WHERE id=$1", row["id"])
            return f"Removed **{discord.utils.escape_markdown(row['name'])}**."
        name = " ".join(name.split())
        if not 1 <= cost <= 2_147_483_647:
            raise commands.BadArgument(
                "Enter a price between 1 and 2,147,483,647 points."
            )
        if not 1 <= len(name) <= 80 or name.lstrip("#").isdigit():
            raise commands.BadArgument(
                "Use a reward name of 1–80 characters, not just a number."
            )
        if len(rows) >= 25:
            raise commands.BadArgument(
                "You can have 25 rewards. Remove one before adding another."
            )
        if any(row["name"].casefold() == name.casefold() for row in rows):
            raise commands.BadArgument("You already have a reward with that name.")
        reward_id = await conn.fetchval(
            """INSERT INTO social_pet_rewards(pair_id, cost, name) VALUES($1,$2,$3)
               ON CONFLICT DO NOTHING RETURNING id""",
            pair["id"],
            cost,
            name,
        )
        if not reward_id:
            raise commands.BadArgument("You already have a reward with that name.")
        return f"Added **#{reward_id} · {discord.utils.escape_markdown(name)}** for **{cost:,}** {current['emoji']}."


async def redeem(
    bot: Fishie,
    pair: asyncpg.Record,
    reward: asyncpg.Record,
    approver: int,
    request_id: int,
) -> str:
    async with bot.pool.acquire() as conn, conn.transaction():
        current = await locked_pair(conn, pair)
        if approver != current["requester_id"]:
            raise commands.BadArgument("Only the owner can approve a redemption.")
        if not await conn.fetchval(
            """SELECT 1 FROM social_pet_rewards
               WHERE pair_id=$1 AND id=$2 AND name=$3 AND cost=$4""",
            pair["id"],
            reward["id"],
            reward["name"],
            reward["cost"],
        ):
            raise commands.BadArgument("That reward is no longer available.")
        balance = await conn.fetchval(
            "SELECT COALESCE(sum(delta),0) FROM social_pet_points WHERE pair_id=$1",
            pair["id"],
        )
        cost = reward["cost"]
        if balance < cost:
            raise commands.BadArgument(
                "There aren't enough points for that reward anymore."
            )
        inserted = await conn.fetchval(
            """INSERT INTO social_pet_points(message_id,pair_id,delta,reason)
               VALUES($1,$2,$3,$4) ON CONFLICT DO NOTHING RETURNING message_id""",
            request_id,
            pair["id"],
            -cost,
            f"Redeemed: {reward['name']}",
        )
        if not inserted:
            raise commands.BadArgument("That request was already processed.")
        emoji = current["emoji"]
        return (
            f"<@{current['recipient_id']}> redeemed **{discord.utils.escape_markdown(reward['name'])}**.\n"
            f"**−{cost:,}** {emoji} · Balance: **{balance - cost:,}** {emoji}"
        )
