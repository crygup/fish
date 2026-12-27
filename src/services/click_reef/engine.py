"""Click Reef rules for Fishie's Discord game.

The caller supplies a trusted clock, serializes writes and settles a player's
save *before* applying an action. No timers, network calls or wallet writes.
"""

from __future__ import annotations

import math
import random
from fractions import Fraction
from functools import lru_cache
from typing import Any

from . import builds, encounters, honors, legacy, production, world
from .catalog import (
    CHALLENGES,
    COSMETICS,
    LATE_GROWTH,
    OFFLINE_TIME,
    POINT_UNIT,
    REBIRTH_MIN,
    RESEARCH,
    SHOP,
    SKILLS,
)
from .production import UNIT as _UNIT
from .production import rate as _rate

State = dict[str, Any]
_LIMIT = 9_000_000_000_000_000  # Fits both JS safe integers and SQL BIGINT.
_RNG = random.SystemRandom()
_GENERATORS = tuple(key for key, item in SHOP.items() if item.kind == "Automation")
_SHOP_ORDER = tuple(sorted(SHOP, key=lambda key: SHOP[key].cost))
_DAILIES = (
    ("taps", 25, "Taps"),
    ("buys", 5, "Upgrades bought"),
    ("spent", 350, "Clicks spent in shop"),
)


class ReefError(ValueError):
    """A validation error safe to display directly to the player."""


def new_state(now: int, legacy: int = 0) -> State:
    return {
        "last": now,
        "offline_level": 0,
        "start": now,
        "balance": 0,
        "earned": 0,
        "carry": 0,
        "lifetime": 0,
        "taps": 0,
        "run_taps": 0,
        "best_rate": 0,
        "fastest": 0,
        "rebirths": 0,
        "points": 0,
        "levels": {},
        "skills": {},
        "research": [],
        "bought_tap": False,
        "bought_generator": False,
        "autobuy": False,
        "cycles": {},
        "charge": 0,
        "combo": 0,
        "last_tap": -100,
        "overdrive_until": 0,
        "day": now // 86400,
        "daily_count": 0,
        "bonus_until": 0,
        "awards": ["legacy"] if legacy else [],
        "challenge": "",
        "completed": [],
        "equipped": "default",
    }


def debit(state: State, amount: int) -> None:
    """Use spendable clicks only. Spending never postpones a rebirth."""
    if type(amount) is not int or amount <= 0:
        raise ReefError("Choose a positive number of clicks.")
    if state["balance"] < amount:
        raise ReefError(f"You need {amount - state['balance']:,} more clicks.")
    state["balance"] -= amount
    if not state["balance"] and "broke" not in state["awards"]:
        state["awards"].append("broke")


def _earn(state: State, micro: int) -> int:
    clicks, state["carry"] = divmod(state["carry"] + micro, _UNIT)
    if clicks:
        state["lifetime"] += clicks
        for key in ("balance", "earned"):
            state[key] = min(_LIMIT, state[key] + clicks)
    return clicks


def _capacity(state: State) -> int:
    if state["challenge"] in {"shallow", "perfect"}:
        return 900
    return OFFLINE_TIME[state.get("offline_level", 0)][0] * 60


def _offline_upgrade(state: State) -> dict[str, int] | None:
    level = state.get("offline_level", 0) + 1
    if level >= len(OFFLINE_TIME) or state["challenge"] in {"shallow", "perfect"}:
        return None
    minutes, price = OFFLINE_TIME[level]
    discount = 5 * state["skills"].get("storage", 0)
    discount += round(100 * world.bonus(state, "storage"))
    if "recycle" in state["research"]:
        discount += 5
    cost = math.ceil(price * (100 - discount) / 100)
    return {"level": level, "capacity": minutes * 60, "cost": cost}


def _buy_offline(state: State, now: int, target: str) -> str:
    upgrade = _offline_upgrade(state)
    if not upgrade or target != str(upgrade["level"]):
        raise ReefError("Check your next offline time upgrade.")
    debit(state, upgrade["cost"])
    state["offline_level"] = upgrade["level"]
    _daily(state, now, buys=1, spent=upgrade["cost"])
    return "Offline time upgraded."


def _idle_income(state: State, paid: int) -> int:
    if "surge" in state["research"]:
        state["charge"] = min(1200, state["charge"] + paid)
    return _earn(state, production.income(state, paid))


def _daily(state: State, now: int, **counts: int) -> None:
    key, goal, _ = _DAILIES[state["day"] % len(_DAILIES)]
    if state["daily_count"] < goal:
        state["daily_count"] = min(goal, state["daily_count"] + counts.get(key, 0))
        if state["daily_count"] == goal:
            state["bonus_until"] = max(state["bonus_until"], now) + 3600


def _progress(state: State, now: int) -> None:
    world.progress(state)
    legacy.track(state)
    current = state["challenge"]
    if current == "speed" and now - state["start"] > 900:
        _leave_challenge(state)
    elif current and state["earned"] >= CHALLENGES[current].goal:
        state["completed"].append(current)
        state["points"] += CHALLENGES[current].points
        _leave_challenge(state)
    state["best_rate"] = max(state["best_rate"], _rate(state, now))
    honors.progress(state, now)


def settle(state: State, now: int) -> int:
    """Bank elapsed production at the old rate; repeated settlement earns zero."""
    # Older saves tracked production seconds, not purchased time.
    state.pop("farm_time", None)
    elapsed = now - state["last"]
    if elapsed < 0:
        return 0
    if elapsed >= 30 * 86400 and "grass" not in state["awards"]:
        state["awards"].append("grass")
    if state["day"] != now // 86400:
        state.update(day=now // 86400, daily_count=0)
    paid = min(elapsed, _capacity(state))
    if state["challenge"] == "speed" and now > state["start"] + 900:
        # A player can bank a winning run after the timer expires.
        cutoff = state["start"] + 900
        if state["last"] < cutoff <= state["last"] + paid:
            from copy import deepcopy

            preview = deepcopy(state)
            _idle_income(preview, cutoff - state["last"])
            if preview["earned"] >= CHALLENGES["speed"].goal:
                state["completed"].append("speed")
                state["points"] += CHALLENGES["speed"].points
        _leave_challenge(state)
    earned = _idle_income(state, paid) if paid else 0
    state["last"] = now
    if state["autobuy"] and state["skills"].get("pilot"):
        # Settle before purchases. New units cannot earn retroactively.
        builds.auto_purchase(
            state, paid // 600 * (1 + state["skills"].get("fabrication", 0))
        )
    _progress(state, now)
    return earned


def _power(state: State, now: int, server_boost: bool = False) -> float:
    levels, skills = state["levels"], state["skills"]
    power = (1 + levels.get("grip", 0)) * (1 + skills.get("strong", 0) / 4)
    if now - state["last_tap"] <= 4 + skills.get("tempo", 0):
        power *= 1 + state["combo"] * levels.get("momentum", 0) / 100
    if "undertow" in state["research"]:
        power *= 1.5
    if now < state["overdrive_until"]:
        power *= 2
    power *= (
        1
        + 0.1 * (now < state["bonus_until"])
        + 0.05 * server_boost
        + world.bonus(state, "tap")
        + builds.tap_bonus(state)
        + encounters.tap_bonus(state, now)
    )
    return round(power * (1 + levels.get("echo", 0) / 10), 6)


def _pulse(state: State, rate: float) -> float:
    ratio = (
        0.01
        * state["levels"].get("pulse", 0)
        * (1 + 0.05 * state["skills"].get("focus", 0))
    )
    return ratio * rate * (2 if "capacitor" in state["research"] else 1)


def _tap(state: State, now: int, rng: random.Random, server_boost: bool) -> str:
    if state["challenge"] == "idle":
        raise ReefError("Finish or abandon Hands Off before tapping.")
    levels, skills = state["levels"], state["skills"]
    state["taps"] += 1
    state["run_taps"] += 1
    together = now - state["last_tap"] <= 4 + skills.get("tempo", 0)
    state["combo"] = (
        min(10, state["combo"] + 1) if together and levels.get("momentum") else 0
    )
    state["last_tap"] = now
    if levels.get("overdrive") and state["run_taps"] % 50 == 0:
        state["overdrive_until"] = now + 5 * levels["overdrive"]

    amount = _power(state, now, server_boost)
    special = ""
    critical = 2 * (levels.get("crit", 0) + skills.get("lucky", 0))
    if state["challenge"] in {"pacifist", "perfect"}:
        critical = 0
    if critical:
        if rng.random() * 100 < critical:
            amount *= (
                (7 if "precision" in state["research"] else 5)
                + skills.get("heavy", 0) / 2
                + world.bonus(state, "critical")
            )
            state["misses"] = 0
            special = "Critical hit"
        else:
            state["misses"] = min(100, state.get("misses", 0) + 1)
    if levels.get("double") and rng.random() * 100 < 5 * levels["double"]:
        amount *= 2
        special = special or "Double tap"
    if skills.get("multi") and rng.random() * 100 < 3 * skills["multi"]:
        amount *= 3
        special = special or "Triple tap"
    if levels.get("pulse") or state["charge"] >= 120:
        rate = _rate(state, now)
        amount += _pulse(state, rate)
        if state["charge"] >= 120:
            state["charge"] -= 120
            amount += 45 * rate
    clicks = _earn(state, round(amount * _UNIT))
    _daily(state, now, taps=1)
    if state["autobuy"]:
        builds.auto_purchase(state, 2 if "helm" in state["research"] else 1)
    encounters.roll(state, now, rng)
    return f"{special} +{clicks:,}" if special else f"+{clicks:,}"


def _projects(state: State) -> int:
    return sum(RESEARCH[key].project for key in state["research"])


def _shop_prerequisite(state: State, key: str) -> str:
    item = SHOP[key]
    challenge = state["challenge"]
    if item.kind == "Automation":
        if challenge in {"manual", "unplugged"}:
            return f"Finish or abandon {CHALLENGES[challenge].name} first."
        if challenge == "pony" and key != "shrimp":
            return "Only Shrimp are allowed."
        if (
            challenge in {"minimal", "perfect"}
            and key not in state["levels"]
            and sum(k in state["levels"] for k in _GENERATORS) >= 3
        ):
            return "Only three generator types are allowed."
    if key == "crit" and challenge in {"pacifist", "perfect"}:
        return "Critical hits are disabled."
    if item.kind == "Tap" and state["challenge"] == "idle":
        return "Finish or abandon Hands Off first."
    if item.needs == "workshop" and not _projects(state):
        return "Choose a workshop project."
    if item.needs == "explore" and "explore" not in state["research"]:
        return "Research Deep Sea Exploration."
    return ""


def _milestone(state: State, unlock: int) -> str:
    return f"Earn {unlock:,} clicks this run." if state["earned"] < unlock else ""


def _shop_lock(state: State, key: str) -> str:
    return _shop_prerequisite(state, key) or _milestone(state, SHOP[key].unlock)


def _price(state: State, key: str, level: int) -> int:
    item = SHOP[key]
    discount = 5 if "recycle" in state["research"] else 0
    if item.kind == "Automation":
        discount += 3 * state["skills"].get("engineering", 0)
        discount += builds.discount(state)
    return _level_cost(key, level, discount, state["challenge"] == "against")


@lru_cache(maxsize=8192)
def _level_cost(key: str, level: int, discount: int, steep: bool) -> int:
    # Float rounding can add a click to a quadrillion-click purchase.
    item = SHOP[key]
    start, growth = LATE_GROWTH.get(key, (level, item.growth))
    price = item.cost * Fraction(str(item.growth)) ** min(start, level)
    if level > start:
        price *= Fraction(str(growth)) ** (level - start)
    if steep:
        price *= Fraction(5 + level, 5)
    return math.ceil(price * (100 - discount) / 100)


def _quote(state: State, key: str, quantity: int) -> tuple[int, int]:
    """Sum individually rounded prices so bulk and single buys always agree."""
    level = state["levels"].get(key, 0)
    count = SHOP[key].limit - level
    if quantity != -1 and quantity > count:
        return 0, 0
    total = 0
    for i in range(count if quantity == -1 else quantity):
        price = _price(state, key, level + i)
        if quantity == -1 and price + total > state["balance"]:
            return i, total
        total += price
    return (count if quantity == -1 else quantity), total


def _buy(state: State, now: int, key: str, quantity: int) -> str:
    if key not in SHOP:
        raise ReefError("Choose a shop upgrade.")
    if quantity != 1 and "bulk" not in state["research"]:
        raise ReefError("Research Bulk Purchasing first.")
    if reason := _shop_lock(state, key):
        raise ReefError(reason)
    level = state["levels"].get(key, 0)
    if level >= SHOP[key].limit:
        raise ReefError("That upgrade is maxed out.")
    count, cost = _quote(state, key, quantity)
    if not count:
        if quantity == -1:
            raise ReefError(
                f"You need {_price(state, key, level) - state['balance']:,} more clicks."
            )
        raise ReefError("That would exceed the maximum level.")
    debit(state, cost)
    state["levels"][key] = level + count
    if SHOP[key].kind == "Tap":
        state["bought_tap"] = True
    else:
        state["bought_generator"] = True
    _daily(state, now, buys=count, spent=cost)
    return f"Bought {count} × {SHOP[key].name}."


def _research_prerequisite(state: State, key: str) -> str:
    item = RESEARCH[key]
    if state["challenge"] == "broke":
        return "Research is disabled."
    if key == "alloy" and "lab" not in state.get("blessings", ()):
        return "Unlock the Pearl Laboratory."
    if key == "cosmos" and not state["levels"].get("universe"):
        return "Buy a Universe."
    if key == "habitat" and not world.complete(state):
        return "Complete a habitat collection."
    if key == "undertow" and not state["skills"].get("adapt"):
        return "Unlock Adaptation."
    if item.project and _projects(state) >= 1 + state["skills"].get("specialize", 0):
        return "No open project slots this run."
    if key == "vault" and not _projects(state):
        return "Choose a workshop project."
    return ""


def _research_lock(state: State, key: str) -> str:
    return _research_prerequisite(state, key) or _milestone(state, RESEARCH[key].unlock)


def _research(state: State, key: str) -> str:
    if key not in RESEARCH:
        raise ReefError("Choose a research upgrade.")
    if key in state["research"]:
        if key == "autobuy":
            state["autobuy"] = not state["autobuy"]
            return f"Auto Purchasing is {'on' if state['autobuy'] else 'off'}."
        raise ReefError("Already researched.")
    if reason := _research_lock(state, key):
        raise ReefError(reason)
    debit(state, RESEARCH[key].cost)
    state["research"].append(key)
    if key == "autobuy":
        state["autobuy"] = True
    return f"Unlocked {RESEARCH[key].name}."


def _upgrade_skill(state: State, key: str) -> str:
    if state["challenge"] == "iron":
        raise ReefError("Skills are disabled during Iron Reef.")
    if key not in SKILLS:
        raise ReefError("Choose a skill.")
    item = SKILLS[key]
    level = state["skills"].get(key, 0)
    if level >= len(item.costs):
        raise ReefError("That skill is maxed out.")
    cost = item.costs[level]
    if cost > state["points"]:
        raise ReefError("Not enough skill points.")
    state["points"] -= cost
    state["skills"][key] = level + 1
    return f"{item.name} reached rank {level + 1}."


def _reward(earned: int) -> int:
    return math.isqrt(earned // POINT_UNIT) if earned >= REBIRTH_MIN else 0


def _record_points(state: State, earned: int) -> int:
    # First clears make pushing beyond the earliest reset worth the extra wait.
    best = state.get("best_run", 0)
    return sum(14 * 2**i for i in range(10) if best < 5_000_000 * 10**i <= earned)


def _inheritance(state: State) -> tuple[list[str], list[str]]:
    skills = state["skills"]
    research = sorted(
        (key for key in state["research"] if not RESEARCH[key].project),
        key=lambda key: RESEARCH[key].cost,
        reverse=True,
    )
    upgrades = sorted(
        (key for key in state["levels"] if SHOP[key].kind == "Tap"),
        key=lambda key: SHOP[key].cost,
        reverse=True,
    )
    keep = skills.get("knowledge", 0) + (
        2 if "memory" in state.get("blessings", ()) else 0
    )
    projects = [
        k
        for k in state["research"]
        if RESEARCH[k].project and (k != "undertow" or skills.get("adapt"))
    ]
    research = research[:keep]
    if "workshop" in state.get("blessings", ()):
        research += projects[:1]
    return research, upgrades[
        : skills.get("inherit", 0) + int(world.bonus(state, "inherit"))
    ]


def _starters(state: State, challenge: str) -> dict[str, int]:
    if challenge in {"manual", "unplugged"}:
        return {}
    levels = {"shrimp": 1 + state["skills"].get("assembly", 0)}
    if challenge:
        return levels
    if state.get("starter") in legacy.STARTERS:
        levels[state["starter"]] = 1
    if salvage := state["skills"].get("salvage", 0):
        for key in ("shrimp", "crab", "turbine"):
            retained = min(salvage, state["levels"].get(key, 0))
            if retained:
                levels[key] = levels.get(key, 0) + retained
    return levels


def _leave_challenge(state: State) -> None:
    if state["challenge"] in {"manual", "unplugged"}:
        state["levels"]["shrimp"] = 1 + state["skills"].get("assembly", 0)
    if "parked_skills" in state:
        state["skills"] = state.pop("parked_skills")
    state["challenge"] = ""


def _spent_points(state: State) -> int:
    return sum(sum(SKILLS[k].costs[:level]) for k, level in state["skills"].items())


def _rebirth(
    state: State, now: int, challenge: str, respec: bool, *, ascend: bool = False
) -> str:
    points = _reward(state["earned"])
    pearls = legacy.ascend_info(state)["reward"] if ascend else 0
    if state["challenge"]:
        raise ReefError("Finish or abandon your challenge first.")
    if ascend and not pearls:
        raise ReefError("You're not ready to ascend.")
    if not points and not ascend:
        raise ReefError(f"Earn {REBIRTH_MIN:,} clicks this run to rebirth.")
    if challenge and (challenge not in CHALLENGES or challenge in state["completed"]):
        raise ReefError("Choose an unfinished challenge.")
    if challenge == "perfect" and "trial" not in state.get("blessings", ()):
        raise ReefError("Unlock Trial by Tide first.")
    points += _record_points(state, state["earned"])
    if not state["bought_tap"] and "untouched" not in state["awards"]:
        state["awards"].append("untouched")
    if (
        not state.get(
            "bought_generator", any(k in state["levels"] for k in _GENERATORS)
        )
        and "unemployed" not in state["awards"]
    ):
        state["awards"].append("unemployed")
    if state["earned"] == REBIRTH_MIN + 1 and "one_more" not in state["awards"]:
        state["awards"].append("one_more")
    if state["earned"] == 6_969_696 and "nice" not in state["awards"]:
        state["awards"].append("nice")
    if respec:
        state["points"] += _spent_points(state)
        state["skills"] = {}
    if ascend:
        state.update(
            ascensions=state.get("ascensions", 0) + 1,
            ascended_at=state["lifetime"],
            dust=0,
            pearls=state.get("pearls", 0) + pearls,
            skills={},
            points=0,
        )
        points = 0
    research, upgrades = _inheritance(state)
    if challenge == "iron":
        state["parked_skills"] = state["skills"]
        state["skills"] = {}
    if challenge in {"iron", "broke"} or ascend:
        research = []
    if challenge in {"iron", "idle"} or ascend:
        upgrades = []
    elapsed = max(1, now - state["start"])
    fresh = new_state(now)
    for key in (
        "taps",
        "lifetime",
        "best_rate",
        "awards",
        "skills",
        "completed",
        "equipped",
        "bonus_until",
        "daily_count",
    ):
        fresh[key] = state[key]
    for key in (
        "world",
        "presets",
        "next_encounter",
        "offline_level",
        "misses",
        "records",
        "mastery",
        "community",
        "encounters",
        "pin",
        "title",
        "profile_title",
        "profile_badges",
        "planet_unlocked",
        "parked_skills",
        "ascensions",
        "ascended_at",
        "blessings",
        "pearls",
        "dust",
        "starter",
    ):
        if key in state:
            fresh[key] = state[key]
    fresh.update(
        fastest=min(elapsed, state["fastest"] or elapsed)
        if not ascend
        else state["fastest"],
        best_run=max(state.get("best_run", 0), state["earned"]),
        points=state["points"] + points,
        rebirths=state["rebirths"] + 1,
        balance=10 * state["skills"].get("prep", 0),
        levels=_starters(state, challenge) | dict.fromkeys(upgrades, 1),
        research=research,
        challenge=challenge,
    )
    state.clear()
    state.update(fresh)
    if ascend:
        return f"Ascended · +{pearls} Pearls"
    return f"Rebirth {state['rebirths']:,} · +{points:,} skill points"


def mutate(
    state: State,
    now: int,
    action: str,
    target: str = "",
    quantity: int = 1,
    *,
    respec: bool = False,
    rng: random.Random = _RNG,
    server_boost: bool = False,
) -> str:
    """Apply one validated action to a settled save. Returns a short receipt."""
    if not isinstance(action, str) or not isinstance(target, str):
        raise ReefError("Choose a valid action.")
    if (
        type(quantity) is not int
        or quantity not in (1, 10, -1)
        or (action != "buy" and quantity != 1)
    ):
        raise ReefError("Choose a valid quantity.")
    if type(respec) is not bool or (respec and action != "rebirth"):
        raise ReefError("You can reset skills on rebirth.")
    if action in ("tap", "collect") and target:
        raise ReefError("Choose a valid action.")
    now = max(state["last"], now)
    if action != "encounter":
        state.pop("encounter", None)
    if action == "tap":
        notice = _tap(state, now, rng, server_boost)
    elif action == "encounter":
        notice = encounters.resolve(state, now, target, rng)
        state["encounters"] = state.get("encounters", 0) + 1
    elif action in world.ACTIONS:
        notice = world.mutate(state, now, action, target, rng)
    elif action == "build":
        notice = builds.apply(state, now, target)
    elif action == "buy":
        notice = _buy(state, now, target, quantity)
    elif action == "buy_offline":
        notice = _buy_offline(state, now, target)
    elif action == "research":
        notice = _research(state, target)
    elif action == "skill":
        notice = _upgrade_skill(state, target)
    elif action in {"mastery", "blessing", "starter"}:
        notice = legacy.spend(state, action, target)
    elif action == "ascend":
        notice = _rebirth(state, now, "", False, ascend=True)
    elif action == "pin":
        notice = honors.pin(state, target)
    elif action == "title":
        if target and (target not in honors.TITLES or target not in state["awards"]):
            raise ReefError("Choose an unlocked title.")
        state["title"] = target
        notice = "Title updated."
    elif action == "rebirth":
        notice = _rebirth(state, now, target, respec)
    elif action == "challenge" and target == "abandon":
        if not state["challenge"]:
            raise ReefError("No active challenge.")
        _leave_challenge(state)
        notice = "Challenge ended."
    elif action == "equip":
        if target not in COSMETICS:
            raise ReefError("Choose a reef color.")
        name, _, requirement = COSMETICS[target]
        if requirement and requirement not in state["awards"]:
            raise ReefError(f"Unlock {honors.GOALS[requirement].name} first.")
        state.setdefault("title", COSMETICS[state["equipped"]][2])
        state["equipped"] = target
        notice = f"Color: {name}."
    elif action == "collect":
        notice = ""
    else:
        raise ReefError("Choose a valid action.")
    _progress(state, now)
    if action in ("tap", "collect") and (reset := builds.auto_rebirth(state, now)):
        _progress(state, now)
        return reset
    return notice


def _row(
    key: str,
    name: str,
    description: str,
    status: str,
    reason: str = "",
    *,
    level: int = 0,
    cost: int = 0,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "id": key,
        "name": name,
        "description": description,
        "level": level,
        "cost": cost,
        "status": status,
        "reason": reason,
        **extra,
    }


def _shop_rows(state: State) -> list[dict[str, Any]]:
    rows = []
    preview = None
    for key in _SHOP_ORDER:
        item = SHOP[key]
        level = state["levels"].get(key, 0)
        # Follow the shop order, even when a later item has a lower threshold.
        # Keep previously bought upgrades accessible on existing saves.
        if (preview and not level) or _shop_prerequisite(state, key):
            continue
        if reason := _milestone(state, item.unlock):
            if not preview:
                preview = _row(key, item.name, "", "locked", reason)
            continue
        maxed = level >= item.limit
        ten_cost = max_qty = max_cost = 0
        if not maxed and "bulk" in state["research"]:
            ten_cost = _quote(state, key, 10)[1]
            max_qty, max_cost = _quote(state, key, -1)
        description = item.description
        if level and key in _GENERATORS:
            milestone = next((v for v in legacy.milestones(key) if v > level), 0)
            if milestone:
                benefit = (
                    {
                        10: "Double output",
                        25: "Evolve",
                        50: "Boost Crab",
                        75: "Double output",
                        100: "Mastery",
                        150: "Evolve again",
                        250: "Title",
                    }.get(milestone, "")
                    if key == "shrimp"
                    else "+10% base"
                )
                description += f" Lv. {milestone}: {benefit}."
        rows.append(
            _row(
                key,
                item.name,
                description,
                "maxed" if maxed else "available",
                level=level,
                cost=0 if maxed else _price(state, key, level),
                kind=item.kind,
                ten_cost=ten_cost,
                max_qty=max_qty,
                max_cost=max_cost,
            )
        )
    if preview:
        rows.append(preview)
    return rows


def _research_rows(state: State) -> list[dict[str, Any]]:
    rows = []
    preview = None
    for key, item in RESEARCH.items():
        owned = key in state["research"]
        if owned:
            if key != "autobuy":
                continue
        elif _research_prerequisite(state, key):
            continue
        elif reason := _milestone(state, item.unlock):
            if not preview:
                preview = _row(key, item.name, "", "locked", reason)
            continue
        rows.append(
            _row(
                key,
                item.name,
                item.description,
                "active" if owned and state["autobuy"] else "available",
                level=int(owned),
                cost=0 if owned else item.cost,
                kind="Project" if item.project else "Research",
            )
        )
    if preview:
        rows.append(preview)
    return rows


def _skill_rows(state: State) -> list[dict[str, Any]]:
    rows = []
    for key, item in SKILLS.items():
        rank = state["skills"].get(key, 0)
        full = rank == len(item.costs)
        reason = "" if state["rebirths"] else "Rebirth to unlock."
        if state["challenge"] == "iron":
            reason = "Disabled during Iron Reef."
        rows.append(
            _row(
                key,
                item.name,
                item.description,
                "maxed" if full else "locked" if reason else "available",
                reason,
                level=rank,
                cost=0 if full else item.costs[rank],
                kind=item.kind,
            )
        )
    return rows


def _challenge_rows(state: State) -> list[dict[str, Any]]:
    rows = []
    for key, item in CHALLENGES.items():
        if key == "perfect" and "trial" not in state.get("blessings", ()):
            continue
        if state["challenge"] == key:
            status, reason = "active", f"{state['earned']:,}/{item.goal:,} clicks"
            if key == "speed":
                reason += f" · Ends <t:{state['start'] + 900}:R>"
        elif key in state["completed"]:
            status, reason = "owned", "Completed"
        elif state["challenge"]:
            continue
        else:
            status, reason = "available", ""
        rows.append(
            _row(key, item.name, item.description, status, reason, points=item.points)
        )
    rows.sort(key=lambda r: r["status"] == "owned")
    return rows


def _cosmetic_rows(state: State) -> list[dict[str, Any]]:
    rows = []
    for key, (name, color, award) in COSMETICS.items():
        reason = ""
        if key == state["equipped"]:
            status = "active"
        elif award and award not in state["awards"]:
            status = "locked"
            reason = f"Unlock {honors.GOALS[award].name}."
        else:
            status = "available"
        rows.append(_row(key, name, "", status, reason, color=color))
    return rows


def _keeps(state: State) -> str:
    skills = state["skills"]
    retained = [f"{n} {SHOP[k].name}" for k, n in _starters(state, "").items()]
    if skills.get("prep"):
        retained.append(f"{skills['prep'] * 10} starter clicks")
    research, upgrades = _inheritance(state)
    retained.extend(RESEARCH[k].name for k in research)
    retained.extend(f"{SHOP[k].name} Lv. 1" for k in upgrades)
    return ", ".join(retained)


def _effects(state: State, now: int) -> str:
    active = []
    if state["bonus_until"] > now:
        active.append(f"+10% for {math.ceil((state['bonus_until'] - now) / 60)}m")
    if state["overdrive_until"] > now:
        active.append(f"Overdrive {state['overdrive_until'] - now}s")
    if state["charge"] >= 120:
        active.append(f"Surge ×{state['charge'] // 120}")
    if state["autobuy"]:
        active.append("Auto Purchasing")
    if threshold := state.get("auto_rebirth"):
        active.append(f"Auto rebirth at {threshold:,}")
    if names := builds.evolved(state):
        active.append(names)
    if buff := encounters.active_buff(state, now):
        active.append(buff)
    return " · ".join(active)


def snapshot(
    state: State, now: int, *, server_boost: bool = False, section: str = ""
) -> dict[str, Any]:
    """Derive the panel from the same prices and locks used for purchases."""
    now = max(state["last"], now)
    reward = _reward(state["earned"])
    next_reward = (reward + 1) ** 2 * POINT_UNIT if reward else REBIRTH_MIN
    _, goal, task = _DAILIES[state["day"] % len(_DAILIES)]
    daily = (
        "Daily complete."
        if state["daily_count"] >= goal
        else f"{task}: {state['daily_count']}/{goal} (+10% for 1h)"
    )
    title = state.get("title", COSMETICS[state["equipped"]][2])
    bonus = _record_points(state, state["earned"])
    rate = _rate(state, now)
    result = {
        **{
            key: state[key]
            for key in (
                "balance",
                "earned",
                "lifetime",
                "rebirths",
                "taps",
                "best_rate",
                "fastest",
                "points",
                "challenge",
                "equipped",
            )
        },
        "rate": rate,
        "power": _power(state, now, server_boost) + _pulse(state, rate),
        "encounter": encounters.panel(state, now),
        "world": world.panel(state, now, detail=section in ("", "explore")),
        "builds": builds.panel(state)
        if section in ("", "builds")
        else builds.available(state),
        "auto_rebirth": state.get("auto_rebirth", 0),
        "capacity": _capacity(state),
        "offline_upgrade": _offline_upgrade(state),
        "reward": reward + bonus if not state["challenge"] else 0,
        "record_bonus": bonus,
        "next_reward": next_reward if next_reward <= _LIMIT else 0,
        "bulk": "bulk" in state["research"],
        "daily": daily,
        "effects": _effects(state, now),
        "refund": _spent_points(state),
        "pin": honors.pinned(state),
        "title": honors.TITLES.get(title, ""),
        "ascensions": state.get("ascensions", 0),
        "pearls": state.get("pearls", 0),
        "ascend": legacy.ascend_info(state),
        "challenges": _challenge_rows(state),
        "cosmetics": _cosmetic_rows(state),
    }
    # A tap shouldn't build the full shop, encyclopedia and trophy cabinet.
    for key, make in (
        ("shop", _shop_rows),
        ("research", _research_rows),
        ("skills", _skill_rows),
        ("achievements", honors.panel),
        ("mastery", legacy.mastery_rows),
    ):
        if section in ("", key):
            result[key] = make(state)
    if section in ("", "rebirth"):
        result["keeps"] = _keeps(state)
        result["respec_keeps"] = _keeps(state | {"skills": {}})
    if section in ("", "ascension"):
        result["ascension"] = legacy.blessings(state)
        if "starter" in state.get("blessings", ()):
            result["starters"] = {k: SHOP[k].name for k in legacy.STARTERS}
            result["starter"] = state.get("starter", "")
    if section in ("", "cosmetics"):
        result["titles"] = {
            k: v for k, v in honors.TITLES.items() if k in state["awards"]
        }
        result["title_id"] = title
    return result
