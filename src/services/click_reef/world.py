"""Permanent exploration, trained companions and expeditions settled on claim."""

from __future__ import annotations

import random
from bisect import bisect_right
from dataclasses import dataclass
from typing import Any

from .habitats import (
    AREAS,
    ARTIFACTS,
    CREATURES,
    ORIGINAL,
    RESTORATION_AWARDS,
    describe,
)

State = dict[str, Any]
ACTIONS = frozenset({"travel", "companion", "expedition", "claim", "explore"})
START = 500
SPECIES_COUNT = len(CREATURES)
HABITAT_COUNT = len(AREAS)
ARTIFACT_COUNT = len(ARTIFACTS)
_XP = (0, 2, 5, 10, 16, 24, 35, 48, 64, 84)
MASTERY_LEVEL = len(_XP)
_FRAGMENTS = 5
_STUDIES = 12
_SLOTS = ("trip", "second")


@dataclass(frozen=True, slots=True)
class Route:
    name: str
    unlock: str
    seconds: int
    description: str
    chance: int
    salvage: int
    xp: int


_ROUTES = {
    "scavenge": Route("Scavenge", "shore", 900, "Clicks", 20, 10, 1),
    "ruins": Route("Explore ruins", "coral", 3600, "+10% boost", 50, 25, 3),
    "treasure": Route("Treasure hunt", "ocean", 14400, "Find a creature", 100, 50, 6),
    "deep": Route("Deep dive", "wreck", 43200, "Find missing species", 100, 100, 12),
    "guardian": Route("Face guardian", "shore", 14400, "Defeat the guardian", 0, 0, 8),
    "patrol": Route(
        "Sanctuary patrol", "shore", 7200, "Study luminous variants", 100, 0, 5
    ),
}


def _available(state: State, key: str) -> bool:
    area = AREAS[key]
    if key == "planet":
        return bool(state.get("planet_unlocked") or state["levels"].get("planet"))
    return (
        state["lifetime"] >= area.clicks
        and state["rebirths"] >= area.rebirths
        and (not area.ascended or "abyss" in state.get("blessings", ()))
    )


def species_name(key: str) -> str:
    return CREATURES[key].name if key in CREATURES else ""


def count(state: State) -> int:
    return len(state.get("world", {}).get("creatures", {}))


def expeditions(state: State) -> int:
    return state.get("world", {}).get("expeditions", 0)


def active_until(state: State) -> int:
    world = state.get("world", {})
    return max((world[k]["ends"] for k in _SLOTS if world.get(k)), default=0)


def _level(world: State, key: str) -> int:
    # Store hundredths so XP bonuses still matter on the shortest routes.
    return bisect_right(_XP, world.get("xp", {}).get(key, 0) // 100)


def metrics(state: State) -> dict[str, int]:
    world = state.get("world", {})
    owned = world.get("creatures", {})
    restored = len(world.get("restored", ()))
    return {
        "creatures": len(owned),
        "original": len(ORIGINAL.intersection(owned)),
        "luminous": sum(owned.values()),
        "artifacts": len(world.get("artifacts", ())),
        "restored": restored,
        "mastered": sum(xp >= _XP[-1] * 100 for xp in world.get("xp", {}).values()),
        "expeditions": expeditions(state),
        "guardians": len(world.get("guardians", ())),
        "legendary": sum(
            CREATURES[k].rarity == "Legendary" for k in owned if k in CREATURES
        ),
        "diversity": sum(
            all(k in owned for k in area.species) for area in AREAS.values()
        ),
    }


def complete(state: State) -> bool:
    owned = state.get("world", {}).get("creatures", {})
    return bool(owned) and any(
        all(key in owned for key in area.species) for area in AREAS.values()
    )


def progress(state: State) -> None:
    """Grant an area's starter once, including on saves predating exploration."""
    if state["lifetime"] < START:
        return
    world = state.setdefault("world", {})
    area = AREAS[world.get("area", "shore")]
    starter = area.species[0]
    world.setdefault("creatures", {}).setdefault(starter, False)
    world.setdefault("companion", starter)


def _crew(state: State) -> list[str]:
    world = state.get("world", {})
    if not world.get("companion"):
        return []
    crew = [world["companion"]]
    if "twin" in state.get("blessings", ()) and world.get("support"):
        crew.append(world["support"])
    return crew


def _strength(state: State, key: str) -> int:
    world = state["world"]
    native = (
        "habitat" in state["research"]
        and key in AREAS[world.get("area", "shore")].species
    )
    return min(
        CREATURES[key].percent + int(native) + _level(world, key) // 5,
        5 if CREATURES[key].effect == "storage" else 7,
    )


_CAPS = {"storage": 5, "burst": 10, "critical": 15, "production": 15, "tap": 15}


def _percent(state: State, effect: str) -> int:
    world = state.get("world", {})
    companions = sum(
        _strength(state, k) for k in _crew(state) if CREATURES[k].effect == effect
    )
    artifacts = sum(
        ARTIFACTS[k].amount
        for k in world.get("equipped", ())
        if ARTIFACTS[k].effect == effect
    )
    return min(_CAPS.get(effect, 100), companions + artifacts)


def bonus(state: State, effect: str) -> float:
    """Return a fractional effect, except for the Anchor's extra inherited rank."""
    amount = _percent(state, effect)
    return amount if effect == "inherit" else amount / 100


def _name(world: State, key: str) -> str:
    name = CREATURES[key].name
    if not world["creatures"][key]:
        return name
    return ("Prismatic " if _level(world, key) == MASTERY_LEVEL else "Luminous ") + name


def _discover(
    state: State,
    area: str,
    rng: random.Random,
    *,
    deep: bool,
    sonar: bool,
    luminous: int,
    notes: int = 1,
) -> str:
    """Deep dives guarantee missing species. Three ordinary sightings guarantee one eligible find."""
    world = state["world"]
    owned = world["creatures"]
    species = AREAS[area].species
    pool = [k for k in species if deep or CREATURES[k].rarity != "Legendary"]
    missing = [k for k in pool if k not in owned]
    misses = world.setdefault("misses", {})
    if not missing:
        key = rng.choice(pool)
    elif deep or misses.get(area, 0) >= 2:
        key = rng.choice(missing)
    elif rng.randrange(100) < (50 if sonar else 25):
        key = rng.choice(pool[2:] or pool[1:])
    else:
        key = pool[1]
    duplicate = key in owned
    misses[area] = misses.get(area, 0) + 1 if missing and duplicate else 0
    shines = rng.randrange(100) < luminous and not owned.get(key)
    if not duplicate or shines:
        owned[key] = shines
        return f"Found {_name(world, key)}!"
    if any(not owned.get(k) for k in species):
        studies = world.setdefault("studies", {})
        studies[area] = min(_STUDIES, studies.get(area, 0) + notes)
        return f"{species_name(key)} · Study {studies[area]}/{_STUDIES}."
    return f"Spotted {species_name(key)}."


def _luminous(state: State, deep: bool) -> int:
    return min(
        10,
        (5 if deep else 1)
        + state["skills"].get("fortune", 0) // 2
        + _percent(state, "luminous"),
    )


def hatch(state: State, rng: random.Random) -> str:
    area = state.get("world", {}).get("area", "shore")
    result = _discover(
        state,
        area,
        rng,
        deep=False,
        sonar="sonar" in state["research"],
        luminous=_luminous(state, False),
    )
    notices = [result]
    _restore(state["world"], area, notices)
    return " ".join(notices)


def _artifact_slots(world: State) -> int:
    restored = len(world.get("restored", ()))
    return 1 + (restored >= 3) + (restored >= 9)


def _has_guardian_trip(world: State, area: str) -> bool:
    return any(
        world[k]["area"] == area and world[k]["id"] == "guardian"
        for k in _SLOTS
        if world.get(k)
    )


def _guardian_level(area: str) -> int:
    return 3 if AREAS[area].species[0] in ORIGINAL else 5


def _guardian_ready(state: State, area: str) -> bool:
    world = state["world"]
    habitat = AREAS[area]
    return (
        area not in world.get("guardians", ())
        and any(
            k in habitat.species and _level(world, k) >= _guardian_level(area)
            for k in _crew(state)
        )
        and not _has_guardian_trip(world, area)
    )


def _remaining(world: State, current: str) -> list[str]:
    area = AREAS[current]
    visits = world.get("visits", {}).get(current, 0)
    found = sum(key in world["creatures"] for key in area.species)
    goals = []
    if visits < area.visits:
        goals.append(f"Expeditions {visits}/{area.visits}")
    if found < len(area.species):
        goals.append(f"Creatures {found}/{len(area.species)}")
    if current not in world.get("artifacts", ()):
        goals.append(
            f"Fragments {world.get('fragments', {}).get(current, 0)}/{_FRAGMENTS}"
        )
    if current not in world.get("built", ()):
        goals.append(f"Repair {area.landmark.lower()}")
    return goals


def _restore(world: State, area: str, notices: list[str]) -> None:
    """The last objective can be a repair, an expedition, or a hatch."""
    if area not in world.get("guardians", ()) or area in world.get("restored", ()):
        return
    if _remaining(world, area):
        return
    restored = world.setdefault("restored", [])
    restored.append(area)
    notices.append(f"{AREAS[area].name} restored!")
    if reward := RESTORATION_AWARDS.get(len(restored)):
        world["artifacts"].append(reward[0])
        notices.append(f"Found {reward[1].name}!")


def _route_available(state: State, area: str, route_id: str) -> bool:
    if route_id == "guardian":
        return _guardian_ready(state, area)
    if route_id == "patrol":
        return area in state["world"].get("restored", ())
    return route_id in _ROUTES and _available(state, _ROUTES[route_id].unlock)


def _duration(state: State, area: str, route: Route) -> int:
    discount = 2 * state["skills"].get("navigation", 0) + _percent(state, "navigation")
    if area in state["world"].get("restored", ()):
        discount += 10
    return round(route.seconds * (100 - min(40, discount)) / 100)


def _slots(state: State) -> tuple[str, ...]:
    return _SLOTS if "fleet" in state.get("blessings", ()) else ("trip",)


def _dispatch(
    state: State, now: int, slot: str, area: str, route_id: str, repeat: bool = False
) -> None:
    """Quote every reward from the departing crew. Never pay for unclaimed cycles."""
    from .engine import _rate

    world = state["world"]
    # A repeat goes back to its original habitat even if the player moved.
    # Its travelling crew should get the native bonus from that habitat only.
    if world.get("area", "shore") != area:
        state = state | {"world": world | {"area": area}}
    route = _ROUTES[route_id]
    duration = _duration(state, area, route)
    amount = max(5, int(_rate(state, now) * duration / 50))
    crew = _crew(state)
    world[slot] = {
        "id": route_id,
        "area": area,
        "crew": crew,
        "companion": _name(world, crew[0]),
        "ends": now + duration,
        "repeat": repeat,
        "sonar": "sonar" in state["research"],
        "clicks": min(5_000, state["earned"] // 100, amount),
        "run": state["rebirths"],
        "boost": 300 + 3 * _percent(state, "boost"),
        "chance": route.chance
        + 2 * state["skills"].get("fortune", 0)
        + _percent(state, "discovery"),
        "salvage": route.salvage
        + 10 * ("mapping" in state["research"])
        + _percent(state, "salvage"),
        "luminous": _luminous(state, route_id == "deep"),
        "xp": route.xp
        * (100 + _percent(state, "xp"))
        * (2 if "nursery" in state["research"] else 1),
    }


def _train(world: State, trip: State, route: Route, notices: list[str]) -> None:
    crew = trip.get("crew")
    if crew is None:
        # Original trips stored only the companion's display name.
        name = trip.get("companion", "").removeprefix("Luminous ")
        crew = [k for k in world["creatures"] if species_name(k) == name]
    xp = world.setdefault("xp", {})
    for key in crew:
        before = _level(world, key)
        xp[key] = min(_XP[-1] * 100, xp.get(key, 0) + trip.get("xp", route.xp * 100))
        level = _level(world, key)
        if level > before:
            notices.append(f"{_name(world, key)} Lv. {level}.")


def _salvage(
    world: State, area: str, chance: int, rng: random.Random, notices: list[str]
) -> None:
    found = world.setdefault("artifacts", [])
    if area in found:
        return
    fragments = world.setdefault("fragments", {})
    # Guarantee a fragment every third expedition, even with bad luck.
    amount, remainder = divmod(chance, 100)
    amount += rng.randrange(100) < remainder
    if world["visits"][area] % 3 == 0:
        amount = max(1, amount)
    if not amount:
        return
    fragments[area] = min(_FRAGMENTS, fragments.get(area, 0) + amount)
    if fragments[area] == _FRAGMENTS:
        found.append(area)
        notices.append(f"Found {ARTIFACTS[area].name}!")
    else:
        notices.append(f"Fragments {fragments[area]}/{_FRAGMENTS}.")


def _claim(state: State, now: int, slot: str, rng: random.Random) -> str:
    from .engine import _UNIT, ReefError, _earn

    world = state["world"]
    trip = world[slot]
    if now < trip["ends"]:
        raise ReefError("Your expedition isn't back yet.")
    del world[slot]
    area, key = trip["area"], trip["id"]
    route = _ROUTES[key]
    world["expeditions"] = world.get("expeditions", 0) + 1
    visits = world.setdefault("visits", {})
    visits[area] = visits.get(area, 0) + 1
    notices: list[str] = []
    _train(world, trip, route, notices)
    if key == "guardian":
        world.setdefault("guardians", []).append(area)
        notices.append(f"Defeated {AREAS[area].guardian}!")
    elif trip["run"] == state["rebirths"] and not state["challenge"]:
        if key == "ruins":
            boost = trip.get("boost", 300)
            state["bonus_until"] = max(now, state["bonus_until"]) + boost
            notices.append(f"+10% boost for {boost // 60}m.")
        elif trip["clicks"]:
            clicks = _earn(state, trip["clicks"] * _UNIT)
            notices.append(f"+{clicks:,} clicks.")
    if key != "guardian" and rng.randrange(100) < trip.get("chance", route.chance):
        notices.append(
            _discover(
                state,
                area,
                rng,
                deep=key == "deep",
                sonar=trip["sonar"],
                luminous=trip.get("luminous", 5 if key == "deep" else 1),
                notes={"deep": 3, "patrol": 2}.get(key, 1),
            )
        )
    _salvage(world, area, trip.get("salvage", route.salvage), rng, notices)
    _restore(world, area, notices)
    if trip.get("repeat") and "repeat" in state.get("blessings", ()):
        _dispatch(state, now, slot, area, key, repeat=True)
        notices.append(f"{route.name} restarted.")
    return " ".join(notices) or "Expedition complete."


def mutate(state: State, now: int, action: str, target: str, rng: random.Random) -> str:
    from .engine import ReefError, debit

    if state["lifetime"] < START:
        raise ReefError(f"Earn {START} lifetime clicks to explore.")
    progress(state)
    world = state["world"]
    owned = world["creatures"]
    current = world.get("area", "shore")
    if action == "claim":
        # Old panels can still claim the original expedition by route ID.
        if target != world.get("trip", {}).get("id"):
            raise ReefError("Choose your current expedition.")
        return _claim(state, now, "trip", rng)
    if action == "explore":
        action, _, target = target.partition(":")
    if action == "travel":
        if target not in AREAS or not _available(state, target):
            raise ReefError("Choose an unlocked area.")
        world["area"] = target
        progress(state)
        return f"Exploring {AREAS[target].name}."
    if action in ("companion", "support"):
        if action == "support":
            if "twin" not in state.get("blessings", ()) or target == world["companion"]:
                raise ReefError("Choose a different second companion.")
            if not target:
                world.pop("support", None)
                return "Second companion removed."
        if target not in owned:
            raise ReefError("Choose a creature you've found.")
        if target == world.get("support") and action == "companion":
            world["support"] = world["companion"]
        world[action] = target
        return f"Equipped {_name(world, target)}."
    if action == "artifact":
        if target not in world.get("artifacts", ()):
            raise ReefError("Choose an artifact you've found.")
        equipped = world.setdefault("equipped", [])
        if target in equipped:
            equipped.remove(target)
            return f"Removed {ARTIFACTS[target].name}."
        if len(equipped) >= _artifact_slots(world):
            raise ReefError("Remove an artifact first.")
        equipped.append(target)
        return f"Equipped {ARTIFACTS[target].name}."
    if action == "study":
        if (
            target not in AREAS[current].species
            or owned.get(target) is not False
            or world.get("studies", {}).get(current, 0) < _STUDIES
        ):
            raise ReefError("Choose an available luminous variant.")
        world["studies"][current] -= _STUDIES
        owned[target] = True
        return f"Found {_name(world, target)}!"
    if action == "repair":
        if target != current or current in world.get("built", ()):
            raise ReefError("Check this habitat's restoration.")
        area = AREAS[current]
        debit(state, area.cost)
        world.setdefault("built", []).append(current)
        notices = [f"Repaired {area.landmark.lower()}."]
        _restore(world, current, notices)
        return " ".join(notices)
    if action == "expedition":
        slot = next((k for k in _slots(state) if not world.get(k)), None)
        if not slot:
            raise ReefError("Finish your expedition first.")
        if not _route_available(state, current, target):
            raise ReefError("Choose an unlocked expedition.")
        _dispatch(state, now, slot, current, target)
        return f"{_ROUTES[target].name} started."
    if action in ("claim", "repeat"):
        slot, _, ends = target.partition(":")
        trip = world.get(slot) if slot in _SLOTS else None
        if not trip or str(trip["ends"]) != ends:
            raise ReefError("Choose your current expedition.")
        if action == "claim":
            return _claim(state, now, slot, rng)
        if "repeat" not in state.get("blessings", ()) or trip["id"] == "guardian":
            raise ReefError("This expedition can't repeat.")
        trip["repeat"] = not trip.get("repeat")
        return "Repeat on claim." if trip["repeat"] else "Repeat off."
    raise ReefError("Choose an exploration action.")


def _option(key: str, label: str, detail: str, **extra: Any) -> State:
    return {"id": key, "name": label, "description": detail, "confirm": "", **extra}


def _group(name: str, description: str, options: list[State]) -> State:
    return {"name": name, "description": description, "options": options}


def _menu(prefix: str, options: list[State]) -> list[State]:
    return [item | {"id": f"{prefix}:{item['id']}"} for item in options]


def _trip_panel(trip: State | None, now: int) -> State | None:
    if not trip:
        return None
    return {
        "id": trip["id"],
        "name": _ROUTES[trip["id"]].name,
        "area": AREAS[trip["area"]].name,
        "ends": trip["ends"],
        "ready": now >= trip["ends"],
        "repeat": trip.get("repeat", False),
    }


def _trip_group(state: State, now: int, routes: list[State]) -> State:
    world = state["world"]
    options = []
    summary = []
    slots = _slots(state)
    for i, slot in enumerate(slots, 1):
        if not (trip := _trip_panel(world.get(slot), now)):
            continue
        key = f"{slot}:{trip['ends']}"
        name = f"{i}. {trip['name']}" if len(slots) > 1 else trip["name"]
        due = "Ready" if trip["ready"] else f"<t:{trip['ends']}:R>"
        summary.append(f"{name} · {due}")
        if trip["ready"]:
            label = "Claim and repeat" if trip["repeat"] else "Claim"
            options.append(_option(f"claim:{key}", f"{label} · {name}", trip["area"]))
        if "repeat" in state.get("blessings", ()) and trip["id"] != "guardian":
            label = "Stop repeating" if trip["repeat"] else "Repeat on claim"
            options.append(_option(f"repeat:{key}", f"{label} · {name}", trip["area"]))
    if len(summary) < len(slots):
        options.extend(_menu("expedition", routes))
    return _group(
        "Expeditions",
        "\n".join(summary) or AREAS[world.get("area", "shore")].name,
        options,
    )


def _restoration(state: State, current: str) -> State:
    world = state["world"]
    area = AREAS[current]
    if current in world.get("restored", ()):
        return _group(
            "Restoration", f"{area.name} restored · 10% shorter trips here.", []
        )
    options = []
    detail = " · ".join(_remaining(world, current))
    if current not in world.get("built", ()):
        options.append(
            _option(
                f"repair:{current}",
                f"Repair {area.landmark.lower()}",
                f"{area.cost:,} clicks",
                confirm=f"Repair {area.landmark.lower()} for {area.cost:,} clicks?",
            )
        )
    if current not in world.get("guardians", ()):
        if _has_guardian_trip(world, current):
            guardian = f"Facing {area.guardian}"
        elif _guardian_ready(state, current):
            guardian = f"Defeat {area.guardian}"
            if any(not world.get(k) for k in _slots(state)):
                options.append(
                    _option(
                        "expedition:guardian",
                        f"Face {area.guardian}",
                        "Guardian expedition",
                    )
                )
            else:
                guardian += " · Finish an expedition first."
        else:
            guardian = f"{area.guardian} · Equip a local Lv. {_guardian_level(current)}+ companion."
        detail = f"{detail}\n{guardian}".strip()
    return _group("Restoration", detail, options)


def _collection_groups(world: State, current: str, groups: State) -> None:
    artifacts = world.get("artifacts", [])
    if artifacts:
        equipped = world.get("equipped", ())
        slots = _artifact_slots(world)
        detail = f"{len(equipped)}/{slots} equipped"
        if slots < 3:
            detail += f" · Next slot at {3 if slots == 1 else 9} restorations"
        options = []
        for key in sorted(artifacts, key=lambda a: a not in equipped):
            item = ARTIFACTS[key]
            name = f"Remove {item.name}" if key in equipped else item.name
            options.append(
                _option(f"artifact:{key}", name, describe(item.effect, item.amount))
            )
        groups["artifacts"] = _group(
            f"Artifacts ({len(artifacts)}/{ARTIFACT_COUNT})", detail, options
        )
    notes = world.get("studies", {}).get(current, 0)
    if notes:
        choices = [
            _option(f"study:{k}", species_name(k), "Unlock luminous variant")
            for k in AREAS[current].species
            if world["creatures"].get(k) is False
        ]
        if choices:
            groups["study"] = _group(
                "Luminous study",
                f"Duplicate sightings · {notes}/{_STUDIES}",
                choices if notes == _STUDIES else [],
            )


def panel(state: State, now: int, *, detail: bool = True) -> State:
    unlocked = state["lifetime"] >= START
    if unlocked and not state.get("world", {}).get("companion"):
        # A preview of an old save might predate the first grant.
        state = state | {"world": {"creatures": {}, **state.get("world", {})}}
        state["world"]["creatures"] = state["world"]["creatures"].copy()
        progress(state)
    world = state.get("world", {})
    owned = world.get("creatures", {})
    current = world.get("area", "shore")
    area = AREAS[current]
    crew = _crew(state)
    effects = dict.fromkeys(CREATURES[k].effect for k in crew)
    groups: State = {}
    areas: list[State] = []
    creatures: list[State] = []
    trips: list[State] = []
    view = {
        "unlocked": unlocked,
        "area": area.name if unlocked else "",
        "area_count": sum(key in owned for key in area.species),
        "area_total": len(area.species),
        "areas": areas,
        "count": len(owned),
        "creatures": creatures,
        "companion": " + ".join(_name(world, k) for k in crew),
        "bonus": " · ".join(
            describe(effect, _percent(state, effect)) for effect in effects
        ),
        "trips": trips,
        "trip": _trip_panel(world.get("trip"), now),
        "second": _trip_panel(world.get("second"), now),
        "groups": groups,
    }
    if not unlocked or not detail:
        return view
    for key, route in _ROUTES.items():
        if not _route_available(state, current, key):
            continue
        minutes, seconds = divmod(_duration(state, current, route), 60)
        hours, minutes = divmod(minutes, 60)
        time = " ".join(
            f"{n}{unit}"
            for n, unit in ((hours, "h"), (minutes, "m"), (seconds, "s"))
            if n
        )
        label = f"Face {area.guardian}" if key == "guardian" else route.name
        trips.append(
            _option(key, label, f"{time} · {route.description}", status="available")
        )
    groups["expeditions"] = _trip_group(state, now, trips)
    for key, habitat in AREAS.items():
        if not _available(state, key):
            continue
        found = [k for k in habitat.species if k in owned]
        label = f"{len(found)}/{len(habitat.species)} creatures"
        if key in world.get("restored", ()):
            label += " · Restored"
        elif any(
            CREATURES[k].rarity == "Legendary" and k not in owned
            for k in habitat.species
        ):
            label += " · Deep dive"
        areas.append(
            _option(
                key,
                habitat.name,
                label,
                status="active" if key == current else "available",
            )
        )
        for k in found:
            item = CREATURES[k]
            level = _level(world, k)
            power = describe(item.effect, _strength(state, k))
            xp = world.get("xp", {}).get(k, 0) // 100
            rank = (
                "Mastered"
                if level == MASTERY_LEVEL
                else f"Lv. {level} ({xp}/{_XP[level]} XP)"
            )
            creatures.append(
                _option(
                    k,
                    _name(world, k),
                    f"{rank} · {item.rarity} · {habitat.name} · {power}",
                    status="active" if k == world["companion"] else "available",
                )
            )
    creatures.sort(key=lambda c: c["id"] not in area.species)
    if len(areas) > 1:
        groups["travel"] = _group("Travel", area.name, _menu("travel", areas))
    groups["companions"] = _group(
        f"Companions ({len(owned)}/{SPECIES_COUNT})",
        f"{view['companion']} · Train on expeditions.",
        _menu("companion", creatures),
    )
    if "twin" in state.get("blessings", ()):
        options = [
            item
            | {
                "status": "active"
                if item["id"] == world.get("support")
                else "available"
            }
            for item in creatures
            if item["id"] != world["companion"]
        ]
        if world.get("support"):
            options.insert(0, _option("", "Remove companion", "Use one companion."))
        groups["support"] = _group(
            "Second companion", view["companion"], _menu("support", options)
        )
    groups["restoration"] = _restoration(state, current)
    _collection_groups(world, current, groups)
    return view
