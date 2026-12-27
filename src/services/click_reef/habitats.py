"""Click Reef field guide. Area, species and relic keys are permanent save IDs."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Area:
    name: str
    species: tuple[str, ...]
    landmark: str
    guardian: str
    cost: int
    visits: int
    clicks: int = 0
    rebirths: int = 0
    ascended: bool = False


@dataclass(frozen=True, slots=True)
class Creature:
    name: str
    rarity: str
    effect: str
    percent: int


# The first species is a free discovery on arrival. Never renumber existing sets.
AREAS = {
    "shore": Area(
        "Shoreline", ("minnow", "star", "hermit"), "Pier", "Shellback", 2_500, 5
    ),
    "coral": Area(
        "Coral Reef",
        ("clownfish", "seahorse", "mantis"),
        "Nursery",
        "Reef Giant",
        10_000,
        8,
        2_500,
    ),
    "ocean": Area(
        "Open Ocean",
        ("flying", "turtle", "manta"),
        "Lightship",
        "Stormfin",
        25_000,
        10,
        25_000,
    ),
    "wreck": Area(
        "Shipwreck",
        ("goby", "moray", "nautilus"),
        "Captain's quarters",
        "The Captain",
        50_000,
        15,
        100_000,
    ),
    "midnight": Area(
        "Midnight Zone",
        ("lantern", "vampire", "angler"),
        "Lantern tower",
        "Blind Warden",
        125_000,
        15,
        rebirths=1,
    ),
    "abyss": Area(
        "The Abyss",
        ("isopod", "dumbo", "dragon"),
        "Observatory",
        "Void Eel",
        250_000,
        15,
        rebirths=5,
    ),
    "trench": Area(
        "Hadal Trench",
        ("snailfish", "amphipod", "ghost"),
        "Lift",
        "The Burrower",
        500_000,
        15,
        rebirths=10,
    ),
}
CREATURES = {
    "minnow": Creature("Minnow", "Common", "tap", 1),
    "star": Creature("Sea Star", "Uncommon", "storage", 2),
    "hermit": Creature("Hermit Crab", "Rare", "production", 2),
    "clownfish": Creature("Clownfish", "Common", "production", 1),
    "seahorse": Creature("Seahorse", "Uncommon", "tap", 2),
    "mantis": Creature("Mantis Shrimp", "Rare", "tap", 3),
    "flying": Creature("Flying Fish", "Common", "storage", 1),
    "turtle": Creature("Sea Turtle", "Uncommon", "storage", 3),
    "manta": Creature("Manta Ray", "Rare", "production", 3),
    "goby": Creature("Goby", "Common", "tap", 2),
    "moray": Creature("Moray Eel", "Rare", "production", 3),
    "nautilus": Creature("Nautilus", "Legendary", "storage", 4),
    "lantern": Creature("Lanternfish", "Common", "production", 2),
    "vampire": Creature("Vampire Squid", "Rare", "storage", 3),
    "angler": Creature("Anglerfish", "Legendary", "tap", 4),
    "isopod": Creature("Giant Isopod", "Common", "storage", 2),
    "dumbo": Creature("Dumbo Octopus", "Rare", "tap", 3),
    "dragon": Creature("Dragonfish", "Legendary", "production", 4),
    "snailfish": Creature("Snailfish", "Common", "tap", 2),
    "amphipod": Creature("Amphipod", "Rare", "production", 3),
    "ghost": Creature("Ghost Shark", "Legendary", "storage", 4),
}
ORIGINAL = frozenset(CREATURES)


def _habitat(
    key: str,
    name: str,
    landmark: str,
    guardian: str,
    cost: int,
    names: tuple[str, str, str, str, str, str],
    *,
    specialty: str,
    clicks: int = 0,
    rebirths: int = 0,
    ascended: bool = False,
) -> None:
    # Each new area includes all six effects, with its specialty on the legendary.
    species = tuple(f"{key}{i}" for i in range(len(names)))
    rarities = ("Common", "Uncommon", "Rare", "Rare", "Epic", "Legendary")
    effects = ("production", "critical", "tap", "burst", "storage", "navigation")
    offset = effects.index(specialty) + 1
    for i, member in enumerate(species):
        effect = effects[(i + offset) % len(effects)]
        CREATURES[member] = Creature(
            names[i], rarities[i], effect, (2, 2, 3, 3, 4, 4)[i]
        )
    AREAS[key] = Area(
        name, species, landmark, guardian, cost, 15, clicks, rebirths, ascended
    )


_habitat(
    "kelp",
    "Kelp Forest",
    "Rope bridge",
    "Old Bark",
    750_000,
    (
        "Pipefish",
        "Kelp Bass",
        "Spiny Lobster",
        "Sea Otter",
        "Wolf Eel",
        "Leafy Seadragon",
    ),
    specialty="production",
    clicks=5_000_000,
)
_habitat(
    "blue",
    "Blue Hole",
    "Dive bell",
    "The Undertow",
    1_500_000,
    (
        "Needlefish",
        "Feather Star",
        "Blind Shrimp",
        "Sea Fan",
        "Cave Ray",
        "Azure Hammerhead",
    ),
    specialty="tap",
    clicks=15_000_000,
)
_habitat(
    "ice",
    "Ice Shelf",
    "Icebreaker",
    "Frostjaw",
    5_000_000,
    ("Icefish", "Snow Crab", "Arctic Char", "Harp Seal", "Narwhal", "Ivory Orca"),
    specialty="storage",
    clicks=50_000_000,
)
_habitat(
    "vents",
    "Black Smokers",
    "Heat exchanger",
    "Cinder King",
    15_000_000,
    (
        "Tube Worm",
        "Vent Shrimp",
        "Sulfur Snail",
        "Pompeii Worm",
        "Yeti Crab",
        "Basalt Hydra",
    ),
    specialty="burst",
    clicks=150_000_000,
)
_habitat(
    "mangrove",
    "Mangrove Delta",
    "Tidal gate",
    "Rootbinder",
    50_000_000,
    (
        "Mudskipper",
        "Archerfish",
        "Fiddler Crab",
        "Mangrove Jack",
        "Sawfish",
        "Jade Crocodile",
    ),
    specialty="critical",
    clicks=500_000_000,
)
_habitat(
    "ruin",
    "Sunken Palace",
    "Throne room",
    "The Lost Regent",
    200_000_000,
    (
        "Trumpetfish",
        "Crown Jelly",
        "Gold Wrasse",
        "Bannerfish",
        "Royal Gramma",
        "Marble Sphinx",
    ),
    specialty="navigation",
    clicks=2_000_000_000,
)
_habitat(
    "storm",
    "Storm Belt",
    "Weather station",
    "Thunderhead",
    1_000_000_000,
    (
        "Blue Runner",
        "Ribbonfish",
        "Electric Ray",
        "Sailfish",
        "Thunderfin Tuna",
        "Tempest Drake",
    ),
    specialty="burst",
    clicks=10_000_000_000,
)
_habitat(
    "glass",
    "Glass Reef",
    "Crystal arch",
    "Prism Eye",
    5_000_000_000,
    (
        "Glass Shrimp",
        "Salp",
        "Mirror Dory",
        "Comb Jelly",
        "Crystal Squid",
        "Diamond Skate",
    ),
    specialty="storage",
    clicks=100_000_000_000,
)
_habitat(
    "moon",
    "Lunar Tide",
    "Moon pool",
    "Eclipse",
    50_000_000_000,
    (
        "Moon Snail",
        "Comet Star",
        "Crescent Ray",
        "Lunar Koi",
        "Orbit Octopus",
        "Silver Cetus",
    ),
    specialty="production",
    clicks=1_000_000_000_000,
)
_habitat(
    "planet",
    "Ocean Planet",
    "Spaceport",
    "Worldbreaker",
    500_000_000_000,
    (
        "Sky Fry",
        "Satellite Crab",
        "Cloud Jelly",
        "Aurora Eel",
        "Nimbus Whale",
        "Halo Manta",
    ),
    specialty="navigation",
    clicks=10_000_000_000_000,
)
_habitat(
    "rift",
    "Gravity Well",
    "Gravity lens",
    "Singularity",
    5_000_000_000_000,
    (
        "Orbit Fry",
        "Gravity Slug",
        "Helix Shrimp",
        "Warp Shark",
        "Vortex Squid",
        "Event Horizon Eel",
    ),
    specialty="tap",
    clicks=100_000_000_000_000,
)
_habitat(
    "stars",
    "Starlit Sea",
    "Star forge",
    "Last Light",
    50_000_000_000_000,
    (
        "Nova Krill",
        "Sunfish",
        "Cosmic Turtle",
        "Nebula Ray",
        "Red Giant Crab",
        "Celestial Dragon",
    ),
    specialty="critical",
    clicks=1_000_000_000_000_000,
)
_habitat(
    "time",
    "Tide of Ages",
    "Clock tower",
    "Timekeeper",
    5_000_000,
    (
        "Trilobite",
        "Sea Scorpion",
        "Ammonite",
        "Coelacanth",
        "Dunkleosteus",
        "Megalodon",
    ),
    specialty="critical",
    rebirths=25,
)
_habitat(
    "dream",
    "Dreaming Deep",
    "Pearl shrine",
    "The Sleeper",
    100_000_000,
    (
        "Dream Guppy",
        "Silk Anemone",
        "Wish Star",
        "Phantom Cuttlefish",
        "Oracle Seal",
        "Eternal Leviathan",
    ),
    specialty="tap",
    ascended=True,
)


@dataclass(frozen=True, slots=True)
class Artifact:
    name: str
    effect: str
    amount: int


# One unique artifact per area, plus sets awarded on restoring multiple areas.
ARTIFACTS = {
    "shore": Artifact("Broken Compass", "navigation", 5),
    "coral": Artifact("Golden Shell", "critical", 5),
    "ocean": Artifact("Captain's Log", "discovery", 8),
    "wreck": Artifact("Ancient Anchor", "inherit", 1),
    "midnight": Artifact("Frozen Pearl", "boost", 20),
    "abyss": Artifact("Cracked Hourglass", "burst", 3),
    "trench": Artifact("Sunken Crown", "contribution", 5),
    "kelp": Artifact("Kelp Necklace", "xp", 20),
    "blue": Artifact("Sapphire Goggles", "salvage", 10),
    "ice": Artifact("Glacier Key", "storage", 3),
    "vents": Artifact("Obsidian Core", "production", 3),
    "mangrove": Artifact("Amber Claw", "tap", 4),
    "ruin": Artifact("Royal Seal", "salvage", 15),
    "storm": Artifact("Thunder Drum", "burst", 4),
    "glass": Artifact("Prism Shard", "luminous", 2),
    "moon": Artifact("Crescent Hook", "critical", 8),
    "planet": Artifact("Solar Sail", "navigation", 8),
    "rift": Artifact("Gravity Stone", "production", 5),
    "stars": Artifact("Star Map", "discovery", 15),
    "time": Artifact("Fossil Tooth", "tap", 5),
    "dream": Artifact("Dreamcatcher", "luminous", 3),
}
RESTORATION_AWARDS = {
    1: ("medal", Artifact("Guardian Medal", "xp", 25)),
    3: ("chart", Artifact("Lost Chart", "salvage", 12)),
    6: ("rudder", Artifact("Silver Rudder", "navigation", 6)),
    9: ("beacon", Artifact("Phantom Beacon", "discovery", 12)),
    12: ("lens", Artifact("Starlight Lens", "luminous", 3)),
    16: ("ember", Artifact("Ember of the Deep", "critical", 10)),
    21: ("heart", Artifact("Heart of the Ocean", "production", 7)),
}
ARTIFACTS.update(RESTORATION_AWARDS.values())


def describe(effect: str, amount: int) -> str:
    return {
        "navigation": "{}% shorter expeditions",
        "critical": "+0.{:02}× critical damage",
        "production": "+{}% production",
        "tap": "+{}% tap power",
        "burst": "+{}% burst speed",
        "storage": "{}% off offline time",
        "discovery": "+{}% discovery chance",
        "inherit": "Keep {} more tap upgrade on rebirth",
        "boost": "+{}% ruins boost time",
        "contribution": "+{}% server project progress",
        "xp": "+{}% companion XP",
        "salvage": "+{}% artifact chance",
        "luminous": "+{}% luminous chance",
    }[effect].format(amount)
