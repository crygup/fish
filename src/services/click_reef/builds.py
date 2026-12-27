"""Optional Click Reef builds. Only the player's saved presets survive rebirth."""

from __future__ import annotations

from typing import Any

from .catalog import POINT_UNIT, REBIRTH_MIN, RESEARCH, SHOP, SKILLS

State = dict[str, Any]
Option = dict[str, str]
Groups = dict[str, dict[str, Any]]

# Each line unlocks a choice of production, manual power or cheaper generators.
_EVOLUTIONS = {
    "crab": (8, ("King Crab", "Fiddler Crab", "Hermit Crab")),
    "turbine": (10, ("Twin Rotor", "Flywheel", "Reclaimer")),
    "shrimp": (25, ("King Shrimp", "Shrimp Colony", "Cleaner Shrimp")),
    "jelly": (10, ("Moon Jelly", "Box Jelly", "Crystal Jelly")),
    "shrimp2": (150, ("Shrimp Swarm", "Snapping Shrimp", "Pearl Shrimp")),
    "whale": (8, ("Blue Whale", "Orca", "Humpback")),
    "octopus": (12, ("Mimic", "Giant Pacific", "Blue Ring")),
    "reactor": (4, ("Fusion", "Fission", "Cooling Tower")),
}
_BRANCHES = ("production", "tap", "discount")


def _level(state: State, key: str) -> int:
    return state["levels"].get("shrimp" if key == "shrimp2" else key, 0)


def available(state: State) -> bool:
    return bool(
        state["rebirths"]
        or state["autobuy"]
        or any(
            _level(state, k) >= goal and k not in state.get("evolutions", {})
            for k, (goal, _) in _EVOLUTIONS.items()
        )
    )


def production_bonus(state: State) -> float:
    return 0.02 * sum(v == "production" for v in state.get("evolutions", {}).values())


def tap_bonus(state: State) -> float:
    return 0.02 * sum(
        2 if _level(state, key) >= 2 * _EVOLUTIONS[key][0] else 1
        for key, branch in state.get("evolutions", {}).items()
        if branch == "tap"
    )


def discount(state: State) -> int:
    return sum(v == "discount" for v in state.get("evolutions", {}).values())


def evolved(state: State) -> str:
    return ", ".join(
        _EVOLUTIONS[key][1][_BRANCHES.index(branch)]
        for key, branch in state.get("evolutions", {}).items()
    )


def _option(target: str, name: str, description: str, confirm: str = "") -> Option:
    return {"id": target, "name": name, "description": description, "confirm": confirm}


def _group(name: str, description: str, options: list[Option]) -> dict[str, Any]:
    return {"name": name, "description": description, "options": options}


def _reserved(state: State) -> str:
    # A reservation is for one specific level, not every future purchase.
    key, level = state.get("reserve_level", ("", 0))
    return key if state["levels"].get(key, 0) == level else ""


def _automation(state: State, groups: Groups) -> None:
    from .engine import _price, _shop_lock

    levels = state["levels"]
    preferred = state.get("priority", "")
    held = _reserved(state)
    priorities = [_option("priority:", "Cheapest", "Buy the cheapest generator.")]
    reserves = (
        [_option("reserve:", "Stop saving", "Release reserved clicks.")] if held else []
    )
    for key, item in SHOP.items():
        level = levels.get(key, 0)
        if level >= item.limit or _shop_lock(state, key):
            continue
        if item.kind == "Automation":
            priorities.append(
                _option(f"priority:{key}", item.name, "Buy first if affordable.")
            )
        if key != held:
            price = _price(state, key, level)
            reserves.append(
                _option(
                    f"reserve:{key}",
                    item.name,
                    f"Keep {price:,} clicks for level {level + 1}.",
                )
            )
    if preferred or len(priorities) > 1:
        groups["priority"] = _group(
            "Purchase priority",
            f"First choice: {SHOP[preferred].name if preferred else 'cheapest'}.",
            [o for o in priorities if o["id"] != f"priority:{preferred}"],
        )
    if reserves:
        groups["reserve"] = _group(
            "Save for an upgrade",
            f"Saving for {SHOP[held].name}."
            if held
            else "Keep clicks aside for a manual purchase.",
            reserves,
        )
    auto = state.get("auto_research")
    toggle = (
        _option("research:off", "Turn off", "Stop buying research.")
        if auto
        else _option(
            "research:on",
            "Turn on",
            "Research first. Skip workshop projects.",
            "Buy research automatically within the same 10% budget? Workshop projects stay manual.",
        )
    )
    groups["automation"] = _group("Auto research", "On." if auto else "Off.", [toggle])


def _plan(state: State, preset: State) -> tuple[list[str], dict[str, int], int, int]:
    """Quote only missing, affordable levels. Apply skill discounts before pricing."""
    from .engine import _price, _shop_lock, _upgrade_skill

    preview = state | {"skills": state["skills"].copy()}
    skills: list[str] = []
    purchases: dict[str, int] = {}
    for key, item in SKILLS.items():
        rank = preview["skills"].get(key, 0)
        for cost in item.costs[rank : preset["skills"].get(key, 0)]:
            if cost > preview["points"]:
                break
            _upgrade_skill(preview, key)
            skills.append(key)

    balance = state["balance"]
    if "bulk" in state["research"]:
        for key, item in SHOP.items():
            level = state["levels"].get(key, 0)
            goal = min(preset["levels"].get(key, 0), item.limit)
            if level >= goal or _shop_lock(preview, key):
                continue
            for rank in range(level, goal):
                price = _price(preview, key, rank)
                if price > balance:
                    break
                balance -= price
                purchases[key] = purchases.get(key, 0) + 1
    return (
        skills,
        purchases,
        state["balance"] - balance,
        state["points"] - preview["points"],
    )


def _presets(state: State) -> dict[str, Any]:
    options = []
    for slot in ("1", "2", "3"):
        preset = state.get("presets", {}).get(slot)
        if preset:
            _, _, clicks, points = _plan(state, preset)
            if clicks or points:
                costs = []
                if clicks:
                    costs.append(f"{clicks:,} clicks")
                if points:
                    costs.append(f"{points} skill point{'s' if points != 1 else ''}")
                cost = " and ".join(costs)
                options.append(
                    _option(
                        f"apply:{slot}:{clicks}:{points}",
                        f"Apply build {slot}",
                        cost,
                        f"Buy missing ranks from build {slot} for {cost}? Only affordable, unlocked ranks are included.",
                    )
                )
        options.append(
            _option(
                f"save:{slot}",
                f"{'Replace' if preset else 'Save'} build {slot}",
                "Save your shop and skill levels.",
                f"Replace build {slot} with your current levels?" if preset else "",
            )
        )
    return _group(
        "Saved builds", "Restoring shop levels needs Bulk Purchasing.", options
    )


def panel(state: State) -> Groups:
    from .engine import _LIMIT, _record_points, _reward

    groups: Groups = {}
    for key, (goal, names) in _EVOLUTIONS.items():
        if _level(state, key) < goal or key in state.get("evolutions", {}):
            continue
        item = "Shrimp II" if key == "shrimp2" else SHOP[key].name
        effects = (
            "+2% production.",
            f"+2% tap power. +4% at level {2 * goal}."
            if key != "shrimp2"
            else "+2% tap power.",
            "1% off generators.",
        )
        groups[f"evolve:{key}"] = _group(
            f"Evolve {item}",
            "Choose one for this run.",
            [
                _option(
                    f"evolve:{key}:{branch}",
                    name,
                    effect,
                    f"Choose **{name}** for this run? {effect}",
                )
                for branch, name, effect in zip(_BRANCHES, names, effects, strict=True)
            ],
        )
    if state["autobuy"] and "autobuy" in state["research"]:
        _automation(state, groups)
    if state["rebirths"] and not state["challenge"]:
        groups["presets"] = _presets(state)
    if state["rebirths"] >= 2 and not state["challenge"]:
        armed = state.get("auto_rebirth")
        options = (
            [_option("rebirth:0", "Turn off", "Rebirth manually.")] if armed else []
        )
        first = max(2, _reward(state["earned"]) + 1)
        for points in range(first, first + 5):
            threshold = max(REBIRTH_MIN, POINT_UNIT * points**2)
            if threshold != armed and threshold <= _LIMIT:
                options.append(
                    _option(
                        f"rebirth:{threshold}",
                        f"{threshold:,} clicks",
                        f"+{points + _record_points(state, threshold):,} skill points",
                        f"Rebirth once at {threshold:,} clicks on tap or collect? Resets your balance, tap upgrades, generators and research.",
                    )
                )
        if options:
            groups["rebirth"] = _group(
                "Auto rebirth",
                f"Once at {armed:,} clicks." if armed else "Off.",
                options,
            )
    return groups


def apply(state: State, now: int, target: str) -> str:
    from .engine import ReefError, _buy, _upgrade_skill

    # Rebuild the choices from the settled save. Reject stale price quotes,
    # locked branches and arbitrary targets instead of trusting menu values.
    option = next(
        (o for g in panel(state).values() for o in g["options"] if o["id"] == target),
        None,
    )
    if option is None:
        raise ReefError("That choice changed. Open Builds again.")
    action, _, value = target.partition(":")
    if action == "evolve":
        key, branch = value.split(":")
        state.setdefault("evolutions", {})[key] = branch
        return f"Unlocked {option['name']}."
    if action == "priority":
        state["priority"] = value
        return f"Priority: {option['name']}."
    if action == "reserve":
        state["reserve_level"] = [value, state["levels"].get(value, 0)]
        return f"Saving for {option['name']}." if value else "Reservation cleared."
    if action == "research":
        state["auto_research"] = value == "on"
        return f"Auto research is {value}."
    if action == "rebirth":
        state["auto_rebirth"] = int(value)
        return (
            f"Auto rebirth at {int(value):,} clicks."
            if int(value)
            else "Auto rebirth is off."
        )
    if action == "save":
        state.setdefault("presets", {})[value] = {
            "levels": state["levels"].copy(),
            "skills": state["skills"].copy(),
        }
        return f"Saved build {value}."
    if action == "apply":
        slot = value.split(":")[0]
        skills, purchases, _, _ = _plan(state, state["presets"][slot])
        for key in skills:
            _upgrade_skill(state, key)
        for key, count in purchases.items():
            _buy(state, now, key, count)
        return f"Applied build {slot}."
    raise ReefError("Choose a build.")


def auto_purchase(state: State, limit: int) -> None:
    """One shared budget for the entire return. Never earn retroactively."""
    from .engine import (
        _GENERATORS,
        _price,
        _research,
        _research_lock,
        _shop_lock,
        debit,
    )

    if limit <= 0 or not state["autobuy"]:
        return
    levels = state["levels"]
    budget = state["balance"] // 10
    held = _reserved(state)
    if held:
        reserve = _price(state, held, levels.get(held, 0))
        budget = min(budget, state["balance"] - reserve)
    if budget <= 0:
        return
    if state.get("auto_research"):
        choices = (
            (item.cost, key)
            for key, item in RESEARCH.items()
            if not item.project
            and key != "autobuy"
            and key not in state["research"]
            and not _research_lock(state, key)
        )
        cost, key = min(choices, default=(0, ""))
        if key and cost <= budget:
            _research(state, key)
            budget -= cost
            limit -= 1

    preferred = state.get("priority")
    for _ in range(limit):
        generators = (
            (key != preferred, _price(state, key, levels.get(key, 0)), key)
            for key in _GENERATORS
            if key != held
            and levels.get(key, 0) < SHOP[key].limit
            and not _shop_lock(state, key)
        )
        _, cost, key = min(
            (entry for entry in generators if entry[1] <= budget),
            default=(False, 0, ""),
        )
        if not key:
            break
        debit(state, cost)
        budget -= cost
        levels[key] = levels.get(key, 0) + 1
        state["bought_generator"] = True


def auto_rebirth(state: State, now: int) -> str:
    """Only explicit taps or collections trigger an armed, single-run reset."""
    from .engine import _rebirth

    goal = state.get("auto_rebirth", 0)
    if goal and state["earned"] >= goal and not state["challenge"]:
        return _rebirth(state, now, "", False)
    return ""
