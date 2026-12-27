"""Cooperative builds and timed server boosts. Neither awards Coins."""

from __future__ import annotations

import time
from typing import Any

from .engine import ReefError, debit
from .weekly import boost_minutes, claim_week, extend_boost
from .world import bonus

PROJECTS = (
    ("Coral Garden", 25_000),
    ("Glowing Cove", 250_000),
    ("Sunken City", 1_000_000),
    ("Abyssal Beacon", 5_000_000),
)


def _project(stage: int) -> dict[str, Any]:
    tier, index = divmod(stage, len(PROJECTS))
    name, cost = PROJECTS[index]
    if tier:
        name += f" {tier + 1}"
        # A rebuilt landmark should never cost less than the one before it.
        # Each additional circuit costs 10x, up to 500T per build.
        cost = (8_000_000, 15_000_000, 25_000_000, 50_000_000)[index]
        cost = min(500_000_000_000_000, cost * 10 ** min(8, tier - 1))
    return {
        "id": str(stage),
        "name": name,
        "goal": cost,
    }


def _panel(
    stage: int,
    progress: int = 0,
    contributed: int = 0,
    boost_until: int = 0,
    species: int = 0,
    rate: int = 100,
) -> dict[str, Any]:
    project = _project(stage)
    return {
        **project,
        "completed": stage,
        "badge": _project(stage - 1)["name"] if stage else "",
        "benefit": f"{boost_minutes(stage)}m weekly boosts",
        "species": species,
        "needed": ((project["goal"] - progress) * 100 + rate - 1) // rate,
        "progress": progress,
        "contributed": contributed,
        "boost_until": boost_until,
        "donated": 0,
    }


async def project(
    conn: Any,
    guild_id: int,
    user_id: int,
    state: dict[str, Any],
    *,
    donation: int | None = None,
    target: str = "",
    now: int | None = None,
) -> tuple[dict[str, Any], str]:
    """Spend only the confirmed amount, against the confirmed stage."""
    if donation is not None:
        await conn.execute(
            "INSERT INTO click_reef_projects(guild_id) VALUES ($1) ON CONFLICT DO NOTHING",
            guild_id,
        )
    row = await conn.fetchrow(
        """SELECT p.completed, p.progress, p.boost_until, cardinality(p.species) AS species,
                  c.stage < p.completed AS pending,
                  CASE WHEN c.stage=p.completed THEN c.amount ELSE 0 END AS contributed
           FROM click_reef_projects p
           LEFT JOIN click_reef_contributions c
           ON c.guild_id=p.guild_id AND c.user_id=$2
           WHERE p.guild_id=$1"""
        + (" FOR UPDATE OF p" if donation is not None else ""),
        guild_id,
        user_id,
    )
    rate = 100 + round(100 * bonus(state, "contribution"))
    current = (
        _panel(
            row["completed"],
            row["progress"],
            row["contributed"],
            row["boost_until"],
            row["species"],
            rate,
        )
        if row
        else _panel(0, rate=rate)
    )
    if donation is None:
        return current, ""
    if now is None:
        now = int(time.time())
    if target.startswith(("week:", "crew:")):
        if donation != 1:
            raise ReefError("Choose a weekly reward.")
        current["boost_until"], current["species"], notice = await claim_week(
            conn, guild_id, user_id, state, now, target
        )
        return current, notice
    if target != current["id"]:
        raise ReefError("That project is complete. Check the next one.")
    remaining = int(current["needed"])
    if donation == -1:
        donation = min(remaining, int(state["balance"]))
    if donation <= 0 or donation > remaining:
        raise ReefError(f"Only {remaining:,} clicks left. Choose a new amount.")
    debit(state, donation)
    stats = state.setdefault("community", {})
    stats["contributed"] = stats.get("contributed", 0) + donation
    # Replacing a row can consume deferred credit before record_week runs.
    # Other contributors keep their stage until their own next transaction.
    stats["projects"] = (
        stats.get("projects", 0)
        + int(bool(row["pending"]))
        + int(donation == remaining)
    )
    stage = current["completed"]
    if donation == remaining:
        await conn.execute(
            "DELETE FROM click_reef_contributions WHERE guild_id=$1 AND user_id=$2",
            guild_id,
            user_id,
        )
        result = _panel(
            stage + 1,
            boost_until=extend_boost(now, current["boost_until"], 1800),
            species=current["species"],
            rate=rate,
        )
        notice = f"{result['badge']} complete. +5% per tap."
    else:
        total = current["contributed"] + donation
        result = _panel(
            stage,
            current["progress"] + donation * rate // 100,
            total,
            current["boost_until"],
            current["species"],
            rate,
        )
        await conn.execute(
            """INSERT INTO click_reef_contributions(user_id, guild_id, stage, amount)
               VALUES($1, $2, $3, $4) ON CONFLICT (user_id, guild_id) DO UPDATE
               SET stage=excluded.stage, amount=excluded.amount""",
            user_id,
            guild_id,
            stage,
            total,
        )
        notice = f"Contributed {donation:,} clicks."
    result["donated"] = donation
    await conn.execute(
        "UPDATE click_reef_projects SET completed=$2, progress=$3, boost_until=$4 WHERE guild_id=$1",
        guild_id,
        result["completed"],
        result["progress"],
        result["boost_until"],
    )
    return result, notice
