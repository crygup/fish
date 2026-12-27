"""Cross-run progression. Mastery and blessings are never included in a skill refund."""

from __future__ import annotations

import math
from functools import cache
from typing import Any

from .catalog import REBIRTH_MIN, SHOP

State = dict[str, Any]
RANK_COSTS = (10, 40, 150, 500, 1800)
BLESSINGS = {
    "starter": ("Founding Fleet", 2, "Choose an original starter generator."),
    "workshop": ("Blueprints", 3, "Carry your first workshop project."),
    "twin": ("Kindred Spirits", 4, "Equip a second companion."),
    "repeat": ("Return Ticket", 3, "Repeat trips when you claim them."),
    "fleet": ("Convoy", 6, "Run a second expedition."),
    "abyss": ("Beyond the Deep", 5, "Explore a hidden habitat."),
    "lab": ("Pearl Laboratory", 4, "Research Pearl Alloy."),
    "memory": ("Long Memory", 5, "Keep two extra research upgrades."),
    "trial": ("Trial by Tide", 3, "Unlock Perfectionist."),
}
STARTERS = ("crab", "turbine", "jelly", "whale")


def track(state: State) -> None:
    records = state.setdefault("records", {})
    for key, level in state["levels"].items():
        if SHOP[key].kind == "Automation" and level > records.get(key, 0):
            records[key] = level
    if "planet" in records:
        state["planet_unlocked"] = True


@cache
def milestones(key: str) -> tuple[int, ...]:
    limit = SHOP[key].limit
    if key == "shrimp":
        return (10, 25, 50, 75, 100, 150, 250)
    return tuple(
        sorted({max(1, math.ceil(limit * n / 100)) for n in (10, 25, 50, 75, 100)})
    )


def _required(key: str, rank: int) -> int:
    if key == "shrimp":
        return (100, 125, 150, 200, 250)[rank]
    limit = SHOP[key].limit
    return math.ceil(limit * (10, 25, 50, 75, 100)[rank] / 100)


def mastery_rows(state: State) -> list[State]:
    rows = []
    for key, level in state.get("records", {}).items():
        if key not in SHOP:
            continue
        rank = state.get("mastery", {}).get(key, 0)
        cost = RANK_COSTS[rank] if rank < 5 else 0
        target = _required(key, rank) if cost else 0
        status = "maxed" if not cost else "locked" if level < target else "available"
        rows.append(
            {
                "id": key,
                "name": SHOP[key].name,
                "level": rank,
                "cost": cost,
                "status": status,
                "description": f"+{5 * rank}% base bonus" if rank else "",
                "reason": f"Reach level {target} (best: {level})."
                if status == "locked"
                else "",
            }
        )
    return sorted(rows, key=lambda row: row["status"] != "available")


def ascend_info(state: State) -> State:
    ascensions = state.get("ascensions", 0)
    goal = 10**10 * (ascensions + 1) ** 2
    earned = state["lifetime"] - state.get("ascended_at", 0)
    dust = state.get("dust", 0)
    reward = 3 + max(0, len(str(earned // goal)) - 1) * 2 + min(5, dust // 86400)
    return {
        "goal": goal,
        "earned": earned,
        "dust": dust,
        "reward": reward
        if earned >= goal
        and state["rebirths"] >= 10
        and state["earned"] >= REBIRTH_MIN
        and not state["challenge"]
        else 0,
    }


def blessings(state: State) -> list[State]:
    return [
        {
            "id": key,
            "name": name,
            "cost": price,
            "description": description,
            "status": "owned" if key in state.get("blessings", ()) else "available",
        }
        for key, (name, price, description) in BLESSINGS.items()
    ]


def spend(state: State, action: str, key: str) -> str:
    from .engine import ReefError

    if action == "mastery":
        item = next((r for r in mastery_rows(state) if r["id"] == key), None)
        if not item or item["status"] != "available" or not state["rebirths"]:
            raise ReefError("Choose an unlocked mastery.")
        if state["points"] < item["cost"]:
            raise ReefError("Not enough skill points.")
        state["points"] -= item["cost"]
        state.setdefault("mastery", {})[key] = item["level"] + 1
        return f"{item['name']} mastery {item['level'] + 1}."
    if action == "starter":
        if key not in STARTERS or "starter" not in state.get("blessings", ()):
            raise ReefError("Choose a starter.")
        state["starter"] = key
        return f"{SHOP[key].name} joins next run."
    if key not in BLESSINGS or key in state.get("blessings", ()):
        raise ReefError("Choose a new blessing.")
    name, price, _ = BLESSINGS[key]
    if state.get("pearls", 0) < price:
        raise ReefError("Not enough Pearls.")
    state["pearls"] -= price
    state.setdefault("blessings", []).append(key)
    return f"Unlocked {name}."
