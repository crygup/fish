"""Short-lived opportunities rolled only on credited manual taps."""

from __future__ import annotations

import random
from typing import Any

from . import world

ODDS = 500
COOLDOWN = 45 * 60
WINDOW = 120

# Display name, action, percentage, duration. One event buff at a time.
_EVENTS = {
    "crab": ("Golden Crab", "Catch", 10, 180),
    "frenzy": ("Feeding Frenzy", "Feed", 25, 30),
    "tide": ("High Tide", "Ride", 10, 300),
    "egg": ("Mysterious Egg", "Hatch", 0, 0),
    "chest": ("Sunken Treasure", "Open", 10, 180),
}


def roll(state: dict[str, Any], now: int, rng: random.Random) -> None:
    if state["lifetime"] < world.START or now < state.get("next_encounter", 0):
        return
    if rng.randrange(ODDS):
        return
    choices = ["crab", "frenzy", "egg", "chest"]
    if state["levels"].get("shrimp") or state["levels"].get("crab"):
        choices.append("tide")
    state["encounter"] = {
        "kind": rng.choice(choices),
        "ends": now + WINDOW,
        "clicks": min(1_000, max(1, state["earned"] // 200)),
    }
    state["next_encounter"] = now + COOLDOWN


def panel(state: dict[str, Any], now: int) -> dict[str, Any] | None:
    event = state.get("encounter")
    if not event or event["ends"] <= now:
        return None
    kind = event["kind"]
    name, button, percent, seconds = _EVENTS[kind]
    target = f"{kind}:{event['ends']}"
    duration = f"{seconds // 60}m" if seconds >= 60 else f"{seconds}s"
    effect = "production" if kind == "tide" else "tap power"
    detail = f"+{percent}% {effect} for {duration}" if percent else "Find a creature"
    choices = {target: button}
    if kind == "chest":
        choices = {
            target: detail,
            f"loot:{event['ends']}": f"{event['clicks']:,} clicks",
        }
    return {"name": name, "detail": detail, "choices": choices, "ends": event["ends"]}


def resolve(state: dict[str, Any], now: int, target: str, rng: random.Random) -> str:
    from .engine import _UNIT, ReefError, _earn

    active = panel(state, now)
    if not active or target not in active["choices"]:
        raise ReefError("That encounter has ended.")
    event = state.pop("encounter")
    if target.startswith("loot:"):
        clicks = _earn(state, event["clicks"] * _UNIT)
        return f"Found {clicks:,} clicks."
    kind = event["kind"]
    if kind == "egg":
        return world.hatch(state, rng)
    state["event_buff"] = kind
    state["event_until"] = now + _EVENTS[kind][3]
    return active["detail"]


def tap_bonus(state: dict[str, Any], now: int) -> float:
    if now < state.get("event_until", 0) and state["event_buff"] != "tide":
        return _EVENTS[state["event_buff"]][2] / 100
    return 0


def tide_until(state: dict[str, Any]) -> int:
    return state.get("event_until", 0) if state.get("event_buff") == "tide" else 0


def active_buff(state: dict[str, Any], now: int) -> str:
    remaining = state.get("event_until", 0) - now
    return f"{_EVENTS[state['event_buff']][0]} {remaining}s" if remaining > 0 else ""
