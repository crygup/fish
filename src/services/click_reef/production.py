"""Production for the current instant and the exact intervals banked while away."""

from __future__ import annotations

from typing import Any

from . import builds, encounters, legacy, world
from .catalog import MACHINES, SHOP

State = dict[str, Any]
UNIT = 1_000_000
# Each clock runs at 1,000 ticks per second before speed bonuses.
PERIODS = {"jelly": 15_000, "whale": 120_000, "tidal": 30_000}


def multiplier(state: State, key: str) -> float:
    level = state["levels"].get(key, 0)
    if not level:
        return 1
    mastery = state.get("mastery", {}).get(key, 0)
    training = state["skills"].get("training", 0)
    bonus = 1 + 0.05 * mastery * (1 + training / 10)
    if key == "shrimp":
        return bonus * (2 if level >= 10 else 1) * (2 if level >= 75 else 1)
    steps = sum(level >= n for n in legacy.milestones(key))
    return bonus * (1 + 0.1 * steps)


def _output(
    state: State, stamp: int, elapsed: int = 0
) -> tuple[int, dict[str, int], int]:
    levels, skills, research = state["levels"], state["skills"], state["research"]
    shrimp, crab, turbine = (levels.get(k, 0) for k in ("shrimp", "crab", "turbine"))
    synergy = 1 + skills.get("network", 0) / 10
    crab_bonus = 0.5 * min(shrimp // 5, 3) * synergy + 0.5 * (shrimp >= 50)

    def units(key: str) -> float:
        return levels.get(key, 0) * multiplier(state, key)

    fleet = sum(n for k, n in levels.items() if SHOP[k].kind == "Automation")
    kinds = sum(SHOP[k].kind == "Automation" for k in levels)
    hatchery = min(5, fleet / 50) if "hatchery" in research else 0
    steady = (
        units("shrimp") / 10 * (1 + hatchery)
        + units("crab") / 2 * (1 + crab_bonus)
        + 3 * units("turbine")
    )
    scale = (
        1
        + 0.08 * units("octopus")
        + 0.15 * units("reactor")
        + 0.10 * skills.get("efficiency", 0)
        + builds.production_bonus(state)
        + world.bonus(state, "production")
        + 0.10 * ("efficient" in research)
        + 0.15 * ("reservoir" in research)
        + 0.10 * ("undertow" in research)
        + 0.01 * kinds * ("network" in research)
    )
    if "sync" in research:
        scale += 0.02 * min(shrimp, crab, turbine, 10) * synergy
    burst = {"jelly": units("jelly") * 180, "whale": units("whale") * 12_000}
    late = any(k in levels for k in MACHINES)
    if late:
        old_bonus = 1 + 0.25 * units("kraken")
        steady *= old_bonus
        away = world.active_until(state) > stamp
        if away and "current" in research:
            scale += 0.25
        if "alloy" in research:
            scale += min(5, world.metrics(state)["restored"]) / 10
        heat = (state.get("heat", 0) + elapsed) // (
            1800 if "thermal" in research else 3600
        )
        high = stamp % 21600 < (7200 if "lunar" in research else 3600)
        boosts = {
            "farm": 1 + world.count(state) / 100,
            "submarine": 1 + int(away),
            "city": 1 + min(1, fleet / 500),
            "vent": 1 + min(3, heat) * 0.15,
            "moon": 1 + 0.5 * high,
        }
        for key in (
            "farm",
            "submarine",
            "kraken",
            "city",
            "vent",
            "leviathan",
            "core",
            "moon",
        ):
            steady += units(key) * MACHINES[key][2] * boosts.get(key, 1)
        cosmic = 2 if "cosmos" in research else 1
        steady *= cosmic
        for key in ("planet", "hole", "universe"):
            steady += units(key) * MACHINES[key][2]
        scale += units("core") * kinds * 0.002
        burst["tidal"] = units("tidal") * MACHINES["tidal"][2] * 30
        for key in burst:
            burst[key] *= (
                cosmic
                * (old_bonus if key != "tidal" else 1)
                * (1 + 0.10 * units("leviathan"))
            )
    if state["challenge"] == "deep":
        scale *= 0.5
    scale *= UNIT
    speed = (
        1000
        + skills.get("overclock", 0) * 100
        + round(world.bonus(state, "burst") * 1000)
    )
    power = (
        1
        + 0.10 * ("resonance" in research)
        + 0.02 * skills.get("coupling", 0) * sum(n > 0 for n in burst.values())
    )
    return (
        round(steady * scale),
        {k: round(v * scale * power) for k, v in burst.items() if v},
        speed,
    )


def rate(state: State, now: int) -> float:
    steady, bursts, speed = _output(state, now)
    average = steady + sum(
        value * speed / PERIODS[key] for key, value in bursts.items()
    )
    percent = (
        100
        + 10 * (now < state["bonus_until"])
        + 10 * (now < encounters.tide_until(state))
    )
    return round(average * percent / (100 * UNIT), 6)


def income(state: State, paid: int) -> int:
    """Return microclicks. Split only when a boost, trip, heat or tide changes."""
    start = state["last"]
    bonus = state["bonus_until"] - start
    tide = encounters.tide_until(state) - start
    edges = {60, 3600, bonus, tide, world.active_until(state) - start}
    if "vent" in state["levels"]:
        period = 1800 if "thermal" in state["research"] else 3600
        edges.update(i * period - state.get("heat", 0) for i in (1, 2, 3))
    if "moon" in state["levels"]:
        for shift in range(-start % 21600, paid + 21600, 21600):
            edges.update(
                (
                    shift,
                    shift - 21600 + (7200 if "lunar" in state["research"] else 3600),
                )
            )
    if "cycles" not in state:
        state["cycles"] = {k: v * 100 for k, v in state.pop("bursts", {}).items()}
    clocks = state["cycles"]
    amount = offset = 0
    for end in sorted({paid, *(edge for edge in edges if 0 < edge < paid)}):
        duration = end - offset
        steady, burst, speed = _output(state, start + offset, offset)
        micro = steady * duration
        for key, value in burst.items():
            count, clocks[key] = divmod(
                clocks.get(key, 0) + duration * speed, PERIODS[key]
            )
            micro += count * value
        percent = 100 + 10 * (offset < bonus) + 10 * (offset < tide)
        if offset >= 60:
            percent += state["skills"].get("sleep", 0) * 5 + 10 * (
                "vault" in state["research"]
            )
        if offset >= 3600:
            percent += (
                state["skills"].get("reserve", 0) + state["levels"].get("reactor", 0)
            ) * 5
        amount += micro * percent
        offset = end
    if "vent" in state["levels"]:
        state["heat"] = min(10800, state.get("heat", 0) + paid)
    if "hole" in state["levels"]:
        dust = (
            paid
            * state["levels"]["hole"]
            * (2 if "singularity" in state["research"] else 1)
        )
        state["dust"] = min(5 * 86400, state.get("dust", 0) + dust)
    return amount // 100
