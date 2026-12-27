"""Profile cosmetics earned from a player's saved Click Reef achievements."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import asyncpg

from . import honors
from .service import _lock_player as lock_player

PREFIX = "reef:"

# Profiles and inventories are public messages, even when viewing your own.
_VISIBLE = """
    r.paused_at IS NULL AND NOT EXISTS (
        SELECT FROM user_settings u WHERE u.user_id=r.user_id AND
        (u.tracking_enabled IS FALSE OR u.game_tracking_enabled IS FALSE
         OR u.game_history_public IS FALSE)
    )
"""


@dataclass(slots=True)
class Rewards:
    titles: list[dict[str, Any]] = field(default_factory=list)
    badges: list[dict[str, Any]] = field(default_factory=list)
    positions: dict[str, int] = field(default_factory=dict)

    @property
    def title(self) -> str | None:
        return next((t["text"] for t in self.titles if t["equipped"]), None)

    def badge_order(self, keys: list[str]) -> list[str]:
        ordered = keys.copy()
        for key in sorted(self.positions, key=self.positions.__getitem__):
            ordered.insert(self.positions[key], key)
        return ordered


async def read(bot: Any, user_id: int) -> Rewards:
    """Read banked awards only, never projected progress or a private save."""
    if not bot.db_cache.user_game_history_is_public(user_id):
        return Rewards()
    try:
        row = await bot.pool.fetchrow(
            f"""SELECT ARRAY(SELECT jsonb_array_elements_text(r.state->'awards')) AS awards,
                       (r.state->'profile_badges')::text AS positions,
                       CASE WHEN NOT EXISTS (
                           SELECT FROM user_titles WHERE user_id=r.user_id AND active AND equipped
                       ) THEN r.state->>'profile_title' END AS title
                FROM click_reefs r WHERE r.user_id=$1 AND {_VISIBLE}""",
            user_id,
        )
    except asyncpg.PostgresError:
        bot.logger.exception("Could not load Click Reef rewards")
        return Rewards()
    if not row:
        return Rewards()
    awards = set(row["awards"])
    return Rewards(
        titles=[
            {"title_key": PREFIX + key, "text": title, "equipped": key == row["title"]}
            for key, title in honors.TITLES.items()
            if key in awards
        ],
        badges=[
            {
                "badge_key": PREFIX + key,
                "badge_source": "reef",
                "emoji_name": icon,
                "text": name,
            }
            for key, (icon, name) in honors.BADGES.items()
            if key in awards
        ],
        positions=json.loads(row["positions"] or "{}"),
    )


def featured(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Show up to three ordered Reef badges; the badge browser keeps them all."""
    visible = []
    count = 0
    for entry in entries:
        if entry.get("badge_source") == "reef":
            count += 1
            if count > 3:
                continue
        visible.append(entry)
    return visible


async def save_positions(conn: Any, user_id: int, keys: list[str]) -> list[str]:
    """Keep achievement IDs in the save so deleting game history removes them."""
    positions = {key: i for i, key in enumerate(keys) if key.startswith(PREFIX)}
    if not positions:
        return keys
    await lock_player(conn, user_id)
    await conn.execute(
        f"""UPDATE click_reefs r SET state=jsonb_set(state, '{{profile_badges}}', $2::text::jsonb)
            WHERE r.user_id=$1 AND {_VISIBLE}""",
        user_id,
        json.dumps(positions),
    )
    return [key for key in keys if key not in positions]


async def equip(conn: Any, user_id: int, title_key: str) -> str | None:
    """Revalidate ownership under the player lock before replacing any title."""
    key = title_key.removeprefix(PREFIX)
    if key not in honors.TITLES:
        return None
    changed = await conn.fetchval(
        f"""UPDATE click_reefs r SET state=jsonb_set(state, '{{profile_title}}', to_jsonb($2::text))
            WHERE r.user_id=$1 AND r.state->'awards' ? $2 AND {_VISIBLE}
            RETURNING true""",
        user_id,
        key,
    )
    return honors.TITLES[key] if changed else None


async def unequip(conn: Any, user_id: int) -> bool:
    return bool(
        await conn.fetchval(
            """UPDATE click_reefs SET state=state-'profile_title'
           WHERE user_id=$1 AND state ? 'profile_title' RETURNING true""",
            user_id,
        )
    )
