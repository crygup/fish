"""Permanent Click Reef milestones. Only saved awards can appear on a profile."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from . import seasons, world
from .catalog import ACHIEVEMENTS, CHALLENGES, COSMETICS, ORIGINAL, SECRETS, SHOP

State = dict[str, Any]


@dataclass(frozen=True, slots=True)
class Goal:
    name: str
    description: str
    group: str
    metric: str = ""
    target: int = 1


GOALS = {key: Goal(*info, "Classics") for key, info in ACHIEVEMENTS.items()}
GOALS.update({key: Goal(*info, "Secrets") for key, info in SECRETS.items()})


def short(n: int) -> str:
    for exp, unit in ((15, "Q"), (12, "T"), (9, "B"), (6, "M"), (3, "K")):
        if n >= 10**exp and not n % (10**exp):
            return f"{n // 10**exp}{unit}"
    return f"{n:,}"


def _track(group: str, metric: str, text: str, levels: dict[int, str]) -> None:
    for amount, name in levels.items():
        GOALS[f"{metric}:{amount}"] = Goal(
            name, text.format(short(amount)), group, metric, amount
        )


_track(
    "Lifetime",
    "lifetime",
    "Earn {} lifetime clicks.",
    {
        1_000: "Small Fry",
        10_000: "Splash Zone",
        100_000: "Making Waves",
        10**7: "Big Catch",
        10**8: "Big Fish",
        10**9: "Billionaire",
        10**10: "Sea Change",
        10**11: "Continental Shelf",
        10**12: "Ocean Tycoon",
        10**13: "New Horizons",
        10**14: "Event Horizon",
        10**15: "Beyond the Ocean",
    },
)
_track(
    "Lifetime",
    "taps",
    "Tap {} times.",
    {
        100: "Testing the Water",
        500: "Finger Food",
        1_000: "Hands On",
        5_000: "Calluses",
        10_000: "Just One More",
        25_000: "Clicksmith",
        50_000: "Carpal Tunnel",
        100_000: "Chronically Online",
    },
)
_track(
    "Lifetime",
    "run",
    "Earn {} in one run.",
    {
        5_000_000: "The Long Haul",
        50_000_000: "Full Steam",
        500_000_000: "No Turning Back",
        5_000_000_000: "Cast Away",
        50_000_000_000: "Uncharted",
        10**12: "Without a Paddle",
    },
)
_track(
    "Lifetime",
    "rate",
    "Reach {}/sec.",
    {
        1: "On the Clock",
        10: "Self Sustaining",
        100: "Clockwork",
        1_000: "Flow State",
        10_000: "Current Affairs",
        100_000: "Powerhouse",
        10**6: "Work Smarter",
        10**7: "Clocking Out",
        10**8: "Infinite Energy",
        10**9: "Perpetual Motion",
    },
)
_track(
    "Lifetime",
    "offline_level",
    "Buy {} offline time upgrades.",
    {
        1: "Lunch Break",
        4: "Siesta",
        7: "Off Duty",
        9: "Half a Day",
        12: "Night Shift",
    },
)
_track(
    "Lifetime",
    "encounters",
    "Catch {} rare encounters.",
    {
        1: "Quick Reflexes",
        5: "Good Timing",
        15: "On the Lookout",
        50: "Never Miss",
    },
)
_track(
    "Legacy",
    "rebirths",
    "Rebirth {} times.",
    {
        5: "Back Again",
        25: "Déjà Vu",
        50: "Changing Tides",
        100: "Here We Go Again",
        250: "Groundhog Day",
        500: "Another Lifetime",
        1_000: "Eternal",
    },
)
_track(
    "Legacy",
    "ascensions",
    "Ascend {} times.",
    {1: "The Ascended", 3: "Afterlife", 10: "Transcendent", 25: "Celestial"},
)
_track(
    "Legacy",
    "blessings",
    "Unlock {} blessings.",
    {1: "A Little Help", 5: "Pearl Diver", 9: "Blessed"},
)
_track(
    "Legacy",
    "skills",
    "Own {} skill ranks.",
    {5: "Apprentice", 25: "Journeyman", 50: "Expert", 75: "Virtuoso", 100: "Scholar"},
)
_track(
    "Legacy",
    "mastery",
    "Earn {} generator mastery ranks.",
    {
        1: "Under Study",
        5: "Specialist",
        15: "Mechanic",
        35: "Chief Engineer",
        60: "Shipwright",
        95: "Architect",
    },
)
_track(
    "Exploration",
    "creatures",
    "Discover {} creatures.",
    {
        5: "Fish Finder",
        10: "Collector",
        25: "School Trip",
        50: "Marine Biologist",
        75: "Oceanographer",
        100: "Fishy Business",
        105: "Encyclopedia",
    },
)
_track("Exploration", "original", "Find all {} original species.", {21: "Archivist"})
_track(
    "Exploration",
    "legendary",
    "Discover {} legendary creatures.",
    {1: "Tall Tale", 3: "Myth Hunter", 5: "Living Legends"},
)
_track(
    "Exploration",
    "expeditions",
    "Finish {} expeditions.",
    {
        1: "Maiden Voyage",
        10: "Sea Legs",
        50: "Navigator",
        100: "Old Salt",
        250: "Voyager",
        500: "Admiral",
        1_000: "Around the World",
    },
)
_track(
    "Exploration",
    "diversity",
    "Complete {} habitat collections.",
    {3: "Rock Pools", 7: "Seven Seas", 12: "Far Shores", 21: "Cartographer"},
)
_track(
    "Collection",
    "luminous",
    "Find {} luminous creatures.",
    {
        1: "First Light",
        3: "Glow Up",
        10: "Shiny Hunter",
        25: "Beacon",
        50: "Bioluminescence",
        105: "Sea of Stars",
    },
)
_track(
    "Collection",
    "artifacts",
    "Collect {} artifacts.",
    {
        1: "Relic",
        5: "Salvager",
        10: "Excavator",
        15: "Curator",
        25: "Treasure Hunter",
        28: "The Collector",
    },
)
_track(
    "Collection",
    "mastered",
    "Master {} creatures.",
    {
        1: "Best Friend",
        5: "Trainer",
        15: "Aquarist",
        30: "Whisperer",
        50: "Wildlife Expert",
        105: "Keeper of the Deep",
    },
)
_track(
    "Collection",
    "guardians",
    "Defeat {} guardians.",
    {1: "First Stand", 5: "Monster Hunter", 10: "Defender", 21: "Last Stand"},
)
_track(
    "Collection",
    "restored",
    "Restore {} habitats.",
    {
        1: "Fresh Start",
        3: "Reef Keeper",
        7: "Restorer",
        14: "Guardian",
        21: "Ocean Overlord",
    },
)
_track(
    "Community",
    "projects",
    "Help finish {} projects.",
    {
        1: "Team Player",
        5: "Helping Hands",
        10: "Community Builder",
        25: "Lightkeeper",
        100: "Harbormaster",
    },
)
_track(
    "Community",
    "voyages",
    "Finish {} group voyages.",
    {1: "All Aboard", 5: "First Mate", 25: "Captain"},
)
_track(
    "Community",
    "raids",
    "Defeat {} different raid bosses.",
    {1: "Squid Squad", 3: "Apex Predator"},
)
_track(
    "Community",
    "contributed",
    "Donate {} clicks.",
    {10_000: "Pitching In", 1_000_000: "Patron", 100_000_000: "Benefactor"},
)
_track(
    "Community",
    "souvenirs",
    "Collect {} seasonal souvenirs.",
    {1: "Keepsake", 3: "Seasoned", 6: "Full Calendar"},
)

for key, item in SHOP.items():
    if item.kind == "Automation":
        _track(
            "Fleet",
            f"level_{key}",
            f"{item.name} level {{}}.",
            {
                min(5, item.limit): f"{item.name} crew",
                item.limit: "Lord of the Shrimp"
                if key == "shrimp"
                else f"{item.name} specialist",
            },
        )
for key, challenge in CHALLENGES.items():
    GOALS[f"clear_{key}"] = Goal(challenge.name, challenge.description, "Challenges")
GOALS.update(
    {
        "engineer": Goal(
            "Master Engineer", "Master every original generator.", "Legacy"
        ),
        "completionist": Goal("Completionist", "Clear every challenge.", "Challenges"),
        "nice": Goal("Nice", "Rebirth at exactly 6,969,696 clicks.", "Secrets"),
        "broke": Goal("Financially Irresponsible", "Spend your last click.", "Secrets"),
        "grass": Goal("Touch Grass", "Take 30 days off.", "Secrets"),
        "retire": Goal("Retirement", "Earn 1B in a run without tapping.", "Secrets"),
        "investment": Goal(
            "Bad Investment", "Own 100 Shrimp and no other machines.", "Secrets"
        ),
        "stack": Goal(
            "How Did We Get Here?",
            "Stack Overdrive, an encounter and a daily boost.",
            "Secrets",
        ),
    }
)

TITLES = {key: title for title, _, key in COSMETICS.values() if key}
TITLES.update(
    {
        key: GOALS[key].name
        for key in (
            "unemployed",
            "balanced",
            "unlucky",
            "one_more",
            "lifetime:1000000000",
            "lifetime:1000000000000",
            "lifetime:1000000000000000",
            "taps:100000",
            "offline_level:12",
            "encounters:50",
            "rebirths:25",
            "rebirths:1000",
            "ascensions:1",
            "ascensions:10",
            "level_shrimp:250",
            "engineer",
            "completionist",
            "clear_unplugged",
            "clear_iron",
            "clear_speed",
            "clear_perfect",
            "creatures:50",
            "luminous:10",
            "luminous:105",
            "restored:21",
            "artifacts:28",
            "original:21",
            "expeditions:1000",
            "mastered:30",
            "projects:25",
            "voyages:25",
            "raids:3",
            "souvenirs:6",
            "retire",
            "grass",
            "nice",
            "stack",
            "investment",
        )
    }
)
TITLES.update(veteran="Deep Sea Diver", unemployed="The Unemployed")
for key, event in seasons.EVENTS.items():
    GOALS[f"season_{key}"] = Goal(
        event.souvenir, f"Complete {event.name}.", "Community"
    )
    TITLES[f"season_{key}"] = event.title

# Icons belong to Discord profiles only. In-game panels stay text-only.
BADGES = {
    key: (icon, GOALS[key].name)
    for key, icon in {
        "champion": "🏆",
        "original:21": "🐚",
        "offline_level:12": "🌙",
        "luminous:10": "✨",
        "restored:21": "🌊",
        "engineer": "⚙️",
        "completionist": "🏅",
        "ascensions:1": "🪐",
        "raids:3": "🦑",
        "projects:25": "⚓",
        "artifacts:28": "🏺",
        "souvenirs:6": "📅",
        "lifetime:1000000000000": "🐋",
        "lifetime:1000000000000000": "🌌",
    }.items()
}


def _metrics(state: State) -> dict[str, int]:
    community = state.get("community", {})
    return {
        **world.metrics(state),
        **{
            k: state.get(k, 0)
            for k in (
                "taps",
                "lifetime",
                "offline_level",
                "encounters",
                "rebirths",
                "ascensions",
            )
        },
        **{k: community.get(k, 0) for k in ("projects", "voyages", "contributed")},
        **{k: len(community.get(k, ())) for k in ("raids", "souvenirs")},
        **{f"level_{k}": n for k, n in state["levels"].items()},
        "run": state["earned"],
        "rate": int(state["best_rate"]),
        "mastery": sum(state.get("mastery", {}).values()),
        "blessings": len(state.get("blessings", ())),
        "skills": sum(state.get("parked_skills", state["skills"]).values()),
    }


def progress(state: State, now: int) -> None:
    metrics = _metrics(state)
    levels = state["levels"]
    completed = set(state["completed"])
    awards = state["awards"]
    earned = set(awards)
    for key, goal in GOALS.items():
        if goal.metric and metrics.get(goal.metric, 0) >= goal.target:
            earned.add(key)
    earned.update(f"clear_{key}" for key in completed)
    earned.update(
        f"season_{event}" for event in state.get("community", {}).get("souvenirs", ())
    )
    for key, met in (
        ("tap", state["taps"]),
        ("shrimp", levels.get("shrimp")),
        (
            "workshop",
            {"reservoir", "surge", "undertow"}.intersection(state["research"]),
        ),
        ("million", state["lifetime"] >= 1_000_000),
        (
            "fleet",
            sum(v for k, v in levels.items() if SHOP[k].kind == "Automation") >= 100,
        ),
        ("rebirth", state["rebirths"]),
        ("veteran", state["rebirths"] >= 10),
        ("champion", {"manual", "idle", "shallow"} <= completed),
        ("completionist", CHALLENGES.keys() <= completed),
        ("naturalist", metrics["diversity"]),
        ("hoarder", state["balance"] >= 1_000_000),
        ("balanced", all(levels.get(k, 0) >= min(10, SHOP[k].limit) for k in ORIGINAL)),
        ("unlucky", state.get("misses", 0) >= 100),
        ("engineer", all(state.get("mastery", {}).get(k) == 5 for k in ORIGINAL)),
        ("retire", not state["run_taps"] and state["earned"] >= 10**9),
        (
            "investment",
            levels.get("shrimp", 0) >= 100
            and not any(k != "shrimp" and SHOP[k].kind == "Automation" for k in levels),
        ),
        (
            "stack",
            min(
                state["overdrive_until"],
                state["bonus_until"],
                state.get("event_until", 0),
            )
            > now,
        ),
    ):
        if met:
            earned.add(key)
    if len(earned) > len(awards):
        awards.extend(sorted(earned.difference(awards)))
    if state.get("pin") in earned:
        del state["pin"]


def pin(state: State, key: str) -> str:
    from .engine import ReefError

    if not key:
        state.pop("pin", None)
        return "Goal unpinned."
    goal = GOALS.get(key)
    if not goal or goal.group == "Secrets" or key in state["awards"]:
        raise ReefError("Choose an unfinished goal.")
    state["pin"] = key
    return f"Pinned {goal.name}."


def pinned(state: State) -> str:
    goal = GOALS.get(state.get("pin", ""))
    if not goal:
        return ""
    if not goal.metric:
        return goal.description
    return f"{goal.name} · {_metrics(state).get(goal.metric, 0):,}/{goal.target:,}"


def panel(state: State) -> list[State]:
    earned = set(state["awards"])
    metrics = _metrics(state)
    items = []
    for key, goal in GOALS.items():
        owned = key in earned
        if not owned and goal.group == "Secrets":
            continue
        detail = goal.description
        if not owned and goal.metric:
            detail += f" ({short(metrics.get(goal.metric, 0))}/{short(goal.target)})"
        items.append(
            {
                "id": key,
                "name": goal.name,
                "group": goal.group,
                "description": detail,
                "status": "owned" if owned else "locked",
                "title": TITLES.get(key, ""),
                "badge": key in BADGES,
                "pinned": state.get("pin") == key,
            }
        )
    return items
