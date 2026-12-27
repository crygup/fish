"""Monday UTC competitions and shared milestones. No work on a timer."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from cachetools import TTLCache

from .engine import ReefError
from .habitats import AREAS
from .world import species_name

_WEEK = 7 * 86400
_OFFSET = 3 * 86400  # The Unix epoch was a Thursday.
_METRICS = {
    "clicks",
    "taps",
    "discoveries",
    "fastest",
    "contributions",
    "expeditions",
    "festival",
}
_BOSSES = (
    ("squid", "Giant Squid", 750),
    ("serpent", "Sea Serpent", 1000),
    ("leviathan", "Leviathan", 1250),
)
_OBJECTIVES = (
    ("Earn clicks", "clicks", 100_000),
    ("Contribute clicks", "contributions", 5_000),
    ("Finish expeditions", "expeditions", 4),
    ("Earn clicks", "clicks", 500_000),
)
_VOYAGES = ("Pearl Crossing", "Storm Passage", "Glass Strait", "Polar Drift")
_AQUARIUM_GOAL = 3
_BOOST_LIMIT = 3600


def _week(now: int) -> int:
    return (now + _OFFSET) // _WEEK


async def record_week(
    conn: Any,
    user_id: int,
    guild_id: int | None,
    now: int,
    *,
    clicks: int = 0,
    taps: int = 0,
    discoveries: int = 0,
    companion: str = "",
    support: str = "",
    fastest: int = 0,
    contributions: int = 0,
    expeditions: int = 0,
    festival: int = 0,
) -> int:
    """Bank deltas and collect deferred project credit under the player's lock."""
    companions = [key for key in (companion, support) if guild_id and species_name(key)]
    return await conn.fetchval(
        """WITH finished AS (
               DELETE FROM click_reef_contributions c USING click_reef_projects p
               WHERE c.user_id=$1 AND c.guild_id=p.guild_id AND c.stage<p.completed
               RETURNING 1
           ), expired AS (
               DELETE FROM click_reef_weeks WHERE user_id=$1 AND week < $3::integer - 1
           ), score AS (
               INSERT INTO click_reef_weeks AS w
                   (user_id,guild_id,week,clicks,taps,discoveries,fastest,contributions,companions,expeditions,festival)
               SELECT $1,$2,$3,$4,$5,$6,$7,$8,$9::text[],$10,$11
               WHERE $4::bigint>0 OR $5::integer>0 OR $6::integer>0 OR $7::bigint>0
                  OR $8::bigint>0 OR cardinality($9)>0 OR $10::integer>0 OR $11::integer>0
               ON CONFLICT (user_id,guild_id,week) DO UPDATE SET
                   clicks=w.clicks+excluded.clicks, taps=w.taps+excluded.taps,
                   discoveries=w.discoveries+excluded.discoveries,
                   fastest=least(w.fastest,excluded.fastest),
                   contributions=w.contributions+excluded.contributions,
                   expeditions=w.expeditions+excluded.expeditions,
                   festival=w.festival+excluded.festival,
                   companions=CASE WHEN w.companions @> excluded.companions THEN w.companions
                                   ELSE ARRAY(SELECT DISTINCT unnest(w.companions || excluded.companions)) END
           )
           SELECT count(*) FROM finished""",
        user_id,
        guild_id or 0,
        _week(now),
        clicks,
        taps,
        discoveries,
        fastest or None,
        contributions,
        companions,
        expeditions,
        festival,
    )


def _member_guild(bot: Any, guild_id: int, viewer_id: int) -> Any:
    guild = bot.get_guild(guild_id)
    if guild is None or guild.get_member(viewer_id) is None:
        raise ReefError("Open Click Reef in your server.")
    if not bot.db_cache.guild_tracking_enabled(guild_id, "games"):
        raise ReefError("Game tracking is off in this server.")
    return guild


_SCORES = """
    SELECT w.user_id, sum(w.clicks) AS clicks, sum(w.taps) AS taps,
           sum(w.discoveries) AS discoveries, min(w.fastest) AS fastest,
           sum(w.contributions) AS contributions, sum(w.expeditions) AS expeditions,
           sum(w.festival) AS festival
    FROM click_reef_weeks w
    LEFT JOIN user_settings u USING(user_id)
    LEFT JOIN guild_settings g USING(guild_id)
    LEFT JOIN guild_opted_out o USING(guild_id)
    WHERE w.week=$1 AND u.game_history_public IS NOT FALSE
      AND u.tracking_enabled IS NOT FALSE AND u.game_tracking_enabled IS NOT FALSE
      AND g.tracking_enabled IS NOT FALSE AND g.history_public IS NOT FALSE
      AND ('games'=ANY(o.items)) IS NOT TRUE
"""


async def weekly_leaderboard(
    bot: Any, metric: str, viewer_id: int, guild_id: int | None = None
) -> list[dict[str, int]]:
    key = metric.removeprefix("weekly_")
    if key not in _METRICS or key == metric:
        raise ReefError("Choose a weekly leaderboard.")
    members = None
    if guild_id is not None:
        guild = _member_guild(bot, guild_id, viewer_id)
        if not bot.db_cache.guild_history_is_public(guild_id):
            raise ReefError("This server's history is private.")
        members = [
            member.id
            for member in guild.members
            if not member.bot and bot.db_cache.user_game_history_is_public(member.id)
        ]
    direction = "ASC" if key == "fastest" else "DESC"
    rows = await bot.pool.fetch(
        f"""WITH scores AS ({_SCORES}
               AND ($2::bigint IS NULL OR w.guild_id=$2)
               AND ($3::bigint[] IS NULL OR w.user_id=ANY($3))
               GROUP BY w.user_id
           )
           SELECT user_id,{key} AS value FROM scores WHERE {key}>0
           ORDER BY value {direction}, user_id LIMIT 10""",
        _week(int(time.time())),
        guild_id,
        members,
    )
    return [
        {"user_id": r["user_id"], "value": int(r["value"])}
        for r in rows
        if bot.db_cache.user_game_history_is_public(r["user_id"])
    ]


async def weekly_winner(bot: Any, user_id: int) -> bool:
    """Global winners (including ties) keep the title for exactly the next week."""
    if not bot.db_cache.user_game_history_is_public(user_id):
        return False
    week = _week(int(time.time())) - 1
    winners = getattr(bot, "_reef_winners", None)
    if winners is None:
        winners = bot._reef_winners = TTLCache[int, set[int]](maxsize=1, ttl=60)
    if week not in winners:
        rows = await bot.pool.fetch(
            f"""WITH scores AS ({_SCORES} GROUP BY w.user_id),
                best AS (
                  SELECT max(clicks) AS clicks, max(taps) AS taps,
                         max(discoveries) AS discoveries, min(fastest) AS fastest,
                         max(contributions) AS contributions, max(expeditions) AS expeditions,
                         max(festival) AS festival
                  FROM scores
                )
                SELECT s.user_id FROM scores s CROSS JOIN best b
                WHERE s.clicks=nullif(b.clicks,0) OR s.taps=nullif(b.taps,0)
                   OR s.discoveries=nullif(b.discoveries,0) OR s.fastest=b.fastest
                   OR s.contributions=nullif(b.contributions,0)
                   OR s.expeditions=nullif(b.expeditions,0)
                   OR s.festival=nullif(b.festival,0)""",
            week,
        )
        winners[week] = {r["user_id"] for r in rows}
    return user_id in winners[week]


def extend_boost(now: int, until: int, seconds: int) -> int:
    """Extend duration only, with at most one hour in reserve."""
    return max(until, min(max(now, until) + seconds, now + _BOOST_LIMIT))


def boost_minutes(completed: int) -> int:
    return 15 + sum(completed >= n for n in (1, 3, 6, 10, 15))


def _aquarium(stocked: list[str]) -> list[str]:
    lines = []
    known = set(stocked)
    for area in AREAS.values():
        names = [species_name(key) for key in area.species if key in known]
        if names:
            lines.append(
                f"**{area.name}** · {len(names)}/{len(area.species)} · {', '.join(names)}"
            )
    return ["\n".join(lines[i : i + 3]) for i in range(0, len(lines), 3)]


@dataclass(frozen=True, slots=True)
class _Rewards:
    boost_until: int
    claimed: int
    species: list[str]
    boss: str
    voyage: bool


async def _milestones(
    db: Any, guild_id: int, user_id: int, now: int
) -> tuple[dict[str, Any], _Rewards]:
    week = _week(now)
    boss_id, boss, hp = _BOSSES[week % len(_BOSSES)]
    row = await db.fetchrow(
        """WITH entries AS (
               SELECT w.user_id, w.taps, w.clicks, w.contributions,
                      CASE WHEN u.game_history_public IS NOT FALSE THEN w.companions END AS companions,
                      w.expeditions, w.expeditions - w.crew_from AS trips
               FROM click_reef_weeks w LEFT JOIN user_settings u USING(user_id)
               WHERE w.guild_id=$1 AND w.week=$2 AND u.tracking_enabled IS NOT FALSE
                 AND u.game_tracking_enabled IS NOT FALSE
           )
           SELECT totals.*, coalesce(p.boost_until,0) AS boost_until,
                  coalesce(p.completed,0) AS completed, coalesce(p.species,'{}') AS stocked,
                  coalesce(p.claim_week,-1) AS claim_week,
                  CASE WHEN p.claim_week=$2 THEN p.claimed ELSE 0 END AS claimed,
                  coalesce(r.state->'community'->'raids' ? $4, false) AS has_raid,
                  coalesce((r.state->'community'->>'voyage_week')::integer,-1) AS voyage_week
           FROM (
               SELECT sum(taps) AS taps, sum(clicks) AS clicks,
                      sum(contributions) AS contributions, sum(expeditions) AS expeditions,
                      sum(trips) AS trips, count(*) FILTER (WHERE trips>0) AS crew,
                      max(taps) FILTER (WHERE user_id=$3) AS my_taps,
                      max(trips) FILTER (WHERE user_id=$3) AS my_trips,
                      ARRAY(SELECT DISTINCT unnest(companions) FROM entries) AS aquarium
               FROM entries
           ) totals LEFT JOIN click_reef_projects p ON p.guild_id=$1
           LEFT JOIN click_reefs r ON r.user_id=$3""",
        guild_id,
        week,
        user_id,
        boss_id,
    )
    objective, metric, goal = _OBJECTIVES[week % len(_OBJECTIVES)]
    if week < row["claim_week"]:
        raise ReefError("A new week started. Refresh to continue.")
    # The shield stops the displayed health bar, not the credit for excess taps.
    # Teammates can unlock it by completing the week's non-tapping objective.
    damage = min(hp, int(row["taps"] or 0))
    progress = int(row[metric] or 0)
    if damage < hp // 3:
        phase = "Engage"
    elif progress < goal:
        phase = "Shielded"
        damage = hp // 3
    elif damage < hp:
        phase = "Finish"
    else:
        phase = "Defeated"

    aquarium = len(row["aquarium"])
    species = sorted(set(row["stocked"]).union(row["aquarium"]))
    new_species = len(species) > len(row["stocked"])
    trips = int(row["trips"] or 0)
    crew = row["crew"]
    trip_goal = 6 if crew >= 2 else 10
    complete = trips >= trip_goal
    voyage = complete and bool(row["my_trips"]) and row["voyage_week"] < week
    raid = damage == hp and (row["my_taps"] or 0) >= 10 and not row["has_raid"]

    # One bit per goal; only claim complete rewards that fit in the bank.
    claimed = row["claimed"]
    new = claimed
    seconds = 60 * boost_minutes(row["completed"])
    room = _BOOST_LIMIT - max(0, row["boost_until"] - now)
    for bit, reached in (
        (1, damage >= hp),
        (2, progress >= goal),
        (4, aquarium >= _AQUARIUM_GOAL),
        (8, complete),
    ):
        if reached and not claimed & bit and room >= seconds:
            new |= bit
            room -= seconds
    until = extend_boost(now, row["boost_until"], (new ^ claimed).bit_count() * seconds)
    rewards = _Rewards(until, new, species, boss_id if raid else "", voyage)
    actions = {}
    if new != claimed or raid or voyage:
        actions[f"week:{week}"] = "Claim rewards"
    elif new_species:
        actions[f"week:{week}"] = "Stock aquarium"
    route = _VOYAGES[week % len(_VOYAGES)]
    if row["my_trips"] is None:
        actions[f"crew:{week}"] = f"Join {route}"
    lines = [
        f"{boss} · {phase} · {damage:,}/{hp:,} taps",
        f"{'Break shield: ' if phase == 'Shielded' else ''}{objective} · {min(goal, progress):,}/{goal:,}",
        f"Aquarium · {min(aquarium, _AQUARIUM_GOAL)}/{_AQUARIUM_GOAL} companions",
        f"{route} · {min(trips, trip_goal)}/{trip_goal} trips"
        + (" · 6 together" if crew < 2 else f" · {crew} crew"),
    ]
    if row["my_trips"] is not None:
        lines.append(f"-# Your expeditions: {row['my_trips']}")
    return {
        "lines": lines,
        "actions": actions,
        "boss": boss,
        "damage": damage,
        "hp": hp,
        "objective": objective,
        "progress": progress,
        "goal": goal,
        "aquarium": aquarium,
        "stocked": len(row["stocked"]),
        "aquarium_pages": _aquarium(row["stocked"]),
        "aquarium_goal": _AQUARIUM_GOAL,
        "ends": (week + 1) * _WEEK - _OFFSET,
        "boost_until": row["boost_until"],
        "claimable": new != claimed,
        "claim_target": f"week:{week}",
    }, rewards


async def server_week(bot: Any, guild_id: int, user_id: int) -> dict[str, Any]:
    """Only aggregate the server on this panel or when claiming a reward."""
    _member_guild(bot, guild_id, user_id)
    panel, _ = await _milestones(bot.pool, guild_id, user_id, int(time.time()))
    return panel


async def claim_week(
    conn: Any, guild_id: int, user_id: int, state: dict[str, Any], now: int, target: str
) -> tuple[int, int, str]:
    """The caller holds the project's row lock across validation and update."""
    panel, rewards = await _milestones(conn, guild_id, user_id, now)
    if target not in panel["actions"]:
        raise ReefError("Refresh to check this week's rewards.")
    week = _week(now)
    if target == f"crew:{week}":
        await conn.execute(
            """INSERT INTO click_reef_weeks AS w (user_id,guild_id,week,crew_from)
               VALUES($1,$2,$3,0) ON CONFLICT (user_id,guild_id,week)
               DO UPDATE SET crew_from=w.expeditions WHERE w.crew_from IS NULL""",
            user_id,
            guild_id,
            week,
        )
        return (
            panel["boost_until"],
            panel["stocked"],
            "Joined. Finish expeditions to help.",
        )

    await conn.execute(
        """UPDATE click_reef_projects SET boost_until=$2,
               claim_week=$3, claimed=$4, species=$5 WHERE guild_id=$1""",
        guild_id,
        rewards.boost_until,
        week,
        rewards.claimed,
        rewards.species,
    )
    community = state.setdefault("community", {})
    if rewards.boss:
        community.setdefault("raids", []).append(rewards.boss)
    if rewards.voyage:
        community["voyage_week"] = week
        community["voyages"] = community.get("voyages", 0) + 1
    return (
        rewards.boost_until,
        len(rewards.species),
        (
            "Server boost: +5% per tap."
            if panel["claimable"]
            else "Rewards claimed."
            if rewards.boss or rewards.voyage
            else "Aquarium updated."
        ),
    )
