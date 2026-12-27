"""Annual, optional keepsakes. Only credited play advances an event."""

from __future__ import annotations

from calendar import isleap
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any


@dataclass(frozen=True, slots=True)
class Event:
    name: str
    souvenir: str
    title: str
    start: tuple[int, int] | None
    days: int
    goals: tuple[tuple[str, int], ...]


EVENTS = {
    "fools": Event(
        "April Fools",
        "Rubber Shark",
        "Court Jester",
        (4, 1),
        7,
        (("taps", 101), ("clicks", 4_101)),
    ),
    "summer": Event(
        "Summer Regatta",
        "Sea Glass Sail",
        "Wave Rider",
        (6, 1),
        30,
        (("trips", 10), ("clicks", 100_000)),
    ),
    "halloween": Event(
        "Halloween",
        "Ghost Lantern",
        "Ghost Captain",
        (10, 18),
        14,
        (("taps", 131), ("trips", 3)),
    ),
    "winter": Event(
        "Winter Festival",
        "Snow Globe",
        "Frost Diver",
        (12, 12),
        20,
        (("trips", 5), ("clicks", 25_000)),
    ),
    "birthday": Event(
        "Fishie's Birthday",
        "Birthday Candle",
        "Party Animal",
        None,
        7,
        (("taps", 67), ("clicks", 6_700)),
    ),
    "anniversary": Event(
        "Reef Anniversary",
        "Founder's Coin",
        "Keeper of Tides",
        (12, 24),
        7,
        (("taps", 100), ("trips", 1)),
    ),
}


def _active(
    now: int, bot_birthdate: datetime | None
) -> Iterator[tuple[str, Event, int, int]]:
    today = datetime.fromtimestamp(now, UTC).date()
    for key, event in EVENTS.items():
        if event.start:
            month, day = event.start
        elif bot_birthdate:
            month, day = bot_birthdate.month, bot_birthdate.day
        else:
            continue
        # A late December birthday can continue into the following year.
        if (month, day) == (2, 29) and not isleap(today.year):
            day = 28
        year = today.year - int(month == 12 and today.month == 1)
        start = date(year, month, day)
        end = start + timedelta(days=event.days)
        if start <= today < end:
            yield (
                key,
                event,
                year,
                int(datetime.combine(end, datetime.min.time(), UTC).timestamp()),
            )


def active(now: int, bot_birthdate: datetime | None = None) -> bool:
    return next(_active(now, bot_birthdate), None) is not None


def _festival(community: dict[str, Any], now: int) -> dict[str, int]:
    day = now // 86400
    score = community.get("festival")
    if not score or score["day"] != day:
        return {"day": day, "taps": 0, "trips": 0}
    return score


def progress(
    state: dict[str, Any],
    now: int,
    action: str,
    *,
    clicks: int,
    expeditions: int,
    bot_birthdate: datetime | None = None,
) -> tuple[str, int]:
    counts = {"taps": int(action == "tap"), "clicks": clicks, "trips": expeditions}
    if not any(counts.values()):
        return "", 0
    current = list(_active(now, bot_birthdate))
    if not current:
        return "", 0
    # A single daily allowance across servers, rebirths and overlapping festivals.
    community = state.setdefault("community", {})
    score = _festival(community, now)
    before = score["taps"] + score["trips"]
    score["taps"] = min(100, score["taps"] + counts["taps"])
    score["trips"] = min(100, score["trips"] + 10 * max(0, expeditions))
    community["festival"] = score
    earned = []
    for key, event, year, _ in current:
        souvenirs = community.setdefault("souvenirs", [])
        if key in souvenirs:
            continue
        events = community.setdefault("events", {})
        if events.get(key, {}).get("year") != year:
            events[key] = {"year": year}
        entry = events[key]
        for metric, goal in event.goals:
            entry[metric] = min(goal, entry.get(metric, 0) + max(0, counts[metric]))
        if all(entry[metric] >= goal for metric, goal in event.goals):
            souvenirs.append(key)
            del events[key]
            earned.append(event.souvenir)
    notice = "Found " + " and ".join(earned) + "!" if earned else ""
    return notice, score["taps"] + score["trips"] - before


def panel(
    state: dict[str, Any], now: int, *, bot_birthdate: datetime | None = None
) -> list[str]:
    community = state.get("community", {})
    lines = []
    for key, event, year, end in _active(now, bot_birthdate):
        if key in community.get("souvenirs", ()):
            lines.append(f"**{event.name}** · {event.souvenir} collected")
            continue
        entry = community.get("events", {}).get(key, {})
        if entry.get("year") != year:
            entry = {}
        lines.append(f"**{event.name}** · {event.souvenir} · Ends <t:{end}:R>")
        lines.append(
            " · ".join(
                f"{entry.get(metric, 0):,}/{goal:,} {metric}"
                for metric, goal in event.goals
            )
        )
    if lines:
        score = _festival(community, now)
        lines.append(
            f"-# Festival points today · Taps {score['taps']}/100 · Trips {score['trips']}/100"
        )
    return lines
