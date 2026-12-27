"""Transactional Click Reef actions. Looking at a save never fills it twice."""

from __future__ import annotations

import json
from typing import Any

from . import honors, seasons, weekly, world
from .engine import ReefError, mutate, new_state, settle, snapshot
from .projects import project

_METRICS = {"lifetime", "best_rate", "taps", "rebirths", "fastest", "ascensions"}
_TAP_INTERVAL_MS = 250
_ACTIONS = {
    *world.ACTIONS,
    "build",
    "encounter",
    "buy",
    "buy_offline",
    "research",
    "skill",
    "mastery",
    "ascend",
    "blessing",
    "starter",
    "pin",
    "title",
    "equip",
    "collect",
    "rebirth",
    "challenge",
    "contribute",
    "tap",
}
_PUBLIC_FIELDS = (
    "balance",
    "earned",
    "lifetime",
    "rebirths",
    "ascensions",
    "taps",
    "best_rate",
    "fastest",
    "rate",
    "power",
    "equipped",
    "challenge",
)

_READ = """
    SELECT r.state::text, r.revision, r.last_interaction_id, r.last_tap_ms,
           floor(extract(epoch FROM clock_timestamp()) * 1000)::bigint AS ms,
           u.tracking_enabled IS NOT FALSE AND u.game_tracking_enabled IS NOT FALSE AS enabled,
           u.game_history_public IS NOT FALSE AS visible,
           u.currency_tracking_enabled IS NOT FALSE AS currency,
           g.tracking_enabled IS NOT FALSE AND ('games'=ANY(o.items)) IS NOT TRUE AS guild_tracking,
           coalesce(p.boost_until, 0) AS boost_until,
           CASE WHEN r.user_id IS NULL OR NOT (r.state->'awards' ? 'legacy') THEN
               (SELECT clicks FROM click_user_totals WHERE user_id=$1)
           END AS legacy
    FROM (VALUES ($1::bigint)) AS id(user_id)
    LEFT JOIN click_reefs r USING(user_id)
    LEFT JOIN user_settings u USING(user_id)
    LEFT JOIN guild_settings g ON g.guild_id=$2
    LEFT JOIN guild_opted_out o ON o.guild_id=$2
    LEFT JOIN click_reef_projects p ON p.guild_id=$2
"""


async def _lock_player(conn: Any, user_id: int) -> None:
    from services.privacy.deletions import PRIVACY_LOCK

    # Serialize taps, including the first one, without blocking other players.
    await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", PRIVACY_LOCK)
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"reef:{user_id}"
    )


class ReefService:
    def __init__(self, bot: Any) -> None:
        self.bot = bot

    async def play(
        self,
        user_id: int,
        guild_id: int | None,
        action: str = "view",
        *,
        target: str = "",
        quantity: int = 1,
        respec: bool = False,
        revision: int | None = None,
        interaction_id: int | None = None,
        section: str = "home",
    ) -> dict[str, Any]:
        write = action != "view"
        if write and (
            action not in _ACTIONS
            or not interaction_id
            or revision is None
            or type(quantity) is not int
            or type(respec) is not bool
        ):
            raise ReefError("Open Click Reef again to continue.")

        async with self.bot.pool.acquire() as conn, conn.transaction():
            if write:
                await _lock_player(conn, user_id)
            row = await conn.fetchrow(_READ, user_id, guild_id)
            cache = self.bot.db_cache
            if not row["enabled"] or not cache.user_game_tracking_enabled(user_id):
                raise ReefError("Turn on game tracking in `/settings privacy` to play.")
            if guild_id and (
                not row["guild_tracking"]
                or not cache.guild_tracking_enabled(guild_id, "games")
            ):
                guild_id = None
            now = row["ms"] // 1000
            state = (
                json.loads(row["state"])
                if row["state"]
                else new_state(now, row["legacy"] or 0)
            )
            # A player can try the old counter after starting a reef. Only
            # manual presses outside this save count towards Old School.
            if (row["legacy"] or 0) > state["taps"] and "legacy" not in state["awards"]:
                state["awards"].append("legacy")
            current = row["revision"] or 0
            last_tap = row["last_tap_ms"] or 0
            last_id = row["last_interaction_id"] or 0
            boost = bool(guild_id and row["boost_until"] > now)
            if action == "tap" and (
                (interaction_id or 0) <= last_id
                or row["ms"] - last_tap < _TAP_INTERVAL_MS
            ):
                # Acknowledge the interaction without crediting it again.
                write = False
            if write and (revision != current or (interaction_id or 0) <= last_id):
                raise ReefError("Your reef changed. Refresh and try again.")

            # Opening another panel or tapping too fast still spends the chance.
            # A duplicate delivery of the original tap is not a new interaction.
            if (
                not write
                and state.get("encounter")
                and (action == "view" or (interaction_id or 0) > last_id)
            ):
                if action == "view":
                    await _lock_player(conn, user_id)
                await conn.execute(
                    """UPDATE click_reefs SET state=state-'encounter'
                       WHERE user_id=$1 AND last_interaction_id=$2""",
                    user_id,
                    last_id,
                )
                state.pop("encounter")
            lifetime = state["lifetime"]
            trips = world.expeditions(state)
            unlocked = set(state["awards"])
            discovered = world.count(state)
            runs, start = state["rebirths"], state["start"]
            offline = settle(state, now)
            notice = ""
            if write and action != "contribute":
                notice = mutate(
                    state,
                    now,
                    action,
                    target,
                    quantity,
                    respec=respec,
                    server_boost=boost,
                )
                if action == "collect" and not notice:
                    notice = "Collected" if offline else "Up to date"
            elif action == "contribute":
                state.pop("encounter", None)
            community = None
            if guild_id and (section == "projects" or action == "contribute"):
                community, message = await project(
                    conn,
                    guild_id,
                    user_id,
                    state,
                    donation=quantity if action == "contribute" else None,
                    target=target,
                    now=now,
                )
                notice = message or notice
                boost = community["boost_until"] > now
            elif action == "contribute":
                raise ReefError("Server projects aren't available here.")

            if write:
                # Taps can arrive in a burst. Invalidate other panels only
                # when the player starts a save or changes its configuration.
                reborn = state["rebirths"] > runs
                if action != "tap" or not current or reborn:
                    current = interaction_id
                expeditions = world.expeditions(state) - trips
                souvenir, festival = seasons.progress(
                    state,
                    now,
                    action,
                    clicks=state["lifetime"] - lifetime,
                    expeditions=expeditions,
                    bot_birthdate=self.bot.user.created_at,
                )
                share = row["visible"] and cache.user_game_history_is_public(user_id)
                crew = state.get("world", {}) if share else {}
                credits = await weekly.record_week(
                    conn,
                    user_id,
                    guild_id,
                    now,
                    clicks=state["lifetime"] - lifetime,
                    taps=int(action == "tap"),
                    discoveries=world.count(state) - discovered,
                    expeditions=expeditions,
                    festival=festival,
                    fastest=max(1, now - start) if reborn and action != "ascend" else 0,
                    contributions=community["donated"] if community else 0,
                    companion=crew.get("companion", ""),
                    support=crew.get("support", "")
                    if "twin" in state.get("blessings", ())
                    else "",
                )
                if credits:
                    totals = state.setdefault("community", {})
                    totals["projects"] = totals.get("projects", 0) + credits
                honors.progress(state, now)
                new_awards = [
                    k
                    for k in state["awards"]
                    if k not in unlocked and k in honors.GOALS
                ]
                if souvenir:
                    notice = souvenir
                elif new_awards and (
                    not notice or notice.startswith("+") or action == "collect"
                ):
                    notice = f"Unlocked {honors.GOALS[new_awards[0]].name}"
                    if len(new_awards) > 1:
                        notice += f" +{len(new_awards) - 1} more"
                await conn.execute(
                    """INSERT INTO click_reefs
                       (user_id, state, revision, last_interaction_id, last_tap_ms)
                       VALUES ($1, $2::text::jsonb, $3, $4, $5)
                       ON CONFLICT(user_id) DO UPDATE SET state=excluded.state,
                           revision=excluded.revision,
                           last_interaction_id=excluded.last_interaction_id,
                           last_tap_ms=excluded.last_tap_ms, paused_at=NULL""",
                    user_id,
                    json.dumps(state),
                    current,
                    interaction_id,
                    row["ms"] if action == "tap" else last_tap,
                )
            if state["rebirths"] > runs:
                section = "home"
            result = snapshot(state, now, server_boost=boost, section=section)
            if section == "daily":
                result["season"] = seasons.panel(
                    state, now, bot_birthdate=self.bot.user.created_at
                )
            result.update(
                revision=current,
                offline=offline,
                notice=notice,
                project=community,
                server_boost=boost,
                public=row["visible"] and cache.user_game_history_is_public(user_id),
            )

        # A multiplier changes production only. The legacy counter and capped
        # Coin ledger get exactly one real button press, after a successful save.
        if write and action == "tap":
            fun = self.bot.get_cog("Fun")
            if fun is not None:
                await fun._record_click(user_id, guild_id, reward=row["currency"])
        if section == "projects" and community and guild_id:
            result["week"] = await weekly.server_week(self.bot, guild_id, user_id)
        if section == "home" and result["public"]:
            result["champion"] = await weekly.weekly_winner(self.bot, user_id)
        return result

    async def stats(self, user_id: int, viewer_id: int) -> dict[str, Any]:
        row = await self.bot.pool.fetchrow(_READ, user_id, None)
        public = (
            row["visible"]
            and row["enabled"]
            and self.bot.db_cache.user_game_history_is_public(user_id)
        )
        if not public and user_id != viewer_id:
            raise ReefError("That player's game history is private.")
        if not row["state"]:
            raise ReefError("No Click Reef stats yet.")
        now = row["ms"] // 1000
        state = json.loads(row["state"])
        if row["enabled"]:
            settle(state, now)
        values = snapshot(state, now, section="stats")
        return {key: values[key] for key in _PUBLIC_FIELDS} | {"public": public}

    async def leaderboard(
        self, metric: str, viewer_id: int, guild_id: int | None = None
    ) -> list[dict[str, Any]]:
        """Rank banked production, not uncollected projections or private saves."""
        if metric.startswith("weekly_"):
            return await weekly.weekly_leaderboard(
                self.bot, metric, viewer_id, guild_id
            )
        if metric not in _METRICS:
            raise ReefError("Choose a leaderboard.")
        members = None
        if guild_id is not None:
            guild = self.bot.get_guild(guild_id)
            if guild is None or guild.get_member(viewer_id) is None:
                raise ReefError("Open the leaderboard in your server.")
            members = [member.id for member in guild.members if not member.bot]
        direction = "ASC" if metric == "fastest" else "DESC"
        rows = await self.bot.pool.fetch(
            f"""SELECT r.user_id, (r.state->>$1)::numeric AS value
                FROM click_reefs r LEFT JOIN user_settings u USING(user_id)
                WHERE u.game_history_public IS NOT FALSE
                  AND u.tracking_enabled IS NOT FALSE
                  AND u.game_tracking_enabled IS NOT FALSE
                  AND ($2::bigint[] IS NULL OR r.user_id=ANY($2))
                  AND (r.state->>$1)::numeric > 0
                ORDER BY value {direction}, r.user_id LIMIT 10""",
            metric,
            members,
        )
        return [
            {
                "user_id": r["user_id"],
                "value": float(r["value"])
                if metric == "best_rate"
                else int(r["value"]),
            }
            for r in rows
            if self.bot.db_cache.user_game_history_is_public(r["user_id"])
        ]
