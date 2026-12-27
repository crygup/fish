"""Click Reef balance knobs, display copy and stable save IDs."""

from __future__ import annotations

from dataclasses import dataclass

REBIRTH_MIN = 500_000
POINT_UNIT = 125_000
SKILL_COSTS = (1, 1, 2, 4, 8)

# Total minutes and the price of this step in clicks. Level zero is free.
OFFLINE_TIME = (
    (30, 0),
    (45, 50_000),
    (60, 125_000),
    (90, 250_000),
    (120, 500_000),
    (180, 1_250_000),
    (240, 2_500_000),
    (360, 5_000_000),
    (480, 10_000_000),
    (720, 25_000_000),
    (960, 50_000_000),
    (1_200, 100_000_000),
    (1_440, 200_000_000),
)


@dataclass(frozen=True, slots=True)
class Upgrade:
    name: str
    description: str
    kind: str
    cost: int
    growth: float
    limit: int
    unlock: int = 0
    needs: str = ""


SHOP = {
    "grip": Upgrade("Click Power", "+1 click per tap.", "Tap", 12, 5, 18),
    "double": Upgrade(
        "Double Tap", "+5% chance to double a tap.", "Tap", 250, 2, 8, 250
    ),
    "momentum": Upgrade(
        "Momentum",
        "+1% per tap in a streak. Max 10 stacks.",
        "Tap",
        750,
        2.4,
        5,
        750,
    ),
    "crit": Upgrade(
        "Critical Click", "+2% chance of a 5× tap.", "Tap", 2_500, 2, 8, 2_500
    ),
    "echo": Upgrade("Echo", "+10% tap power.", "Tap", 10_000, 2.5, 5, 10_000),
    "overdrive": Upgrade(
        "Overdrive",
        "Every 50 taps: 2× power for 5s per level.",
        "Tap",
        50_000,
        3,
        5,
        50_000,
    ),
    "shrimp": Upgrade("Shrimp", "+0.1/s.", "Automation", 36, 1.52, 250),
    "crab": Upgrade(
        "Crab",
        "+0.5/s. +50% per 5 Shrimp (max 3).",
        "Automation",
        180,
        1.6,
        150,
        300,
    ),
    "turbine": Upgrade(
        "Turbine", "+3/s.", "Automation", 1_500, 1.7, 100, 2_500, "workshop"
    ),
    "jelly": Upgrade(
        "Jellyfish",
        "+180 every 15s.",
        "Automation",
        12_000,
        1.8,
        75,
        12_000,
        "workshop",
    ),
    "octopus": Upgrade(
        "Octopus",
        "+8% production.",
        "Automation",
        85_000,
        1.9,
        50,
        85_000,
        "explore",
    ),
    "whale": Upgrade(
        "Whale",
        "+12,000 every 2 minutes.",
        "Automation",
        600_000,
        2,
        40,
        600_000,
        "explore",
    ),
    "reactor": Upgrade(
        "Deep Sea Reactor",
        "+15% production. +5% after an hour away.",
        "Automation",
        5_000_000,
        2.2,
        8,
        5_000_000,
        "explore",
    ),
}

ORIGINAL = tuple(k for k, item in SHOP.items() if item.kind == "Automation")
# Keep the opening price curve, then make the higher milestones attainable.
# (First discounted level, subsequent price multiplier.)
LATE_GROWTH = {
    "grip": (9, 2.4),
    "shrimp": (30, 1.055),
    "crab": (25, 1.095),
    "turbine": (20, 1.15),
    "jelly": (16, 1.22),
    "octopus": (12, 1.35),
    "whale": (10, 1.45),
}

# Price and unlock match. Larger machines are bought less often.
MACHINES = {
    "farm": ("Coral Farm", 15_000_000, 120, 25, "Grows with each species."),
    "submarine": ("Submarine", 50_000_000, 200, 22, "Double on expeditions."),
    "tidal": ("Tidal Plant", 150_000_000, 400, 20, "Pays in waves every 30s."),
    "kraken": ("Kraken", 500_000_000, 750, 18, "Boosts older machines."),
    "city": ("Underwater City", 2_000_000_000, 1_600, 16, "Grows with your fleet."),
    "vent": ("Thermal Vent", 10_000_000_000, 5_000, 15, "Heats up over 3h."),
    "leviathan": ("Leviathan", 50_000_000_000, 14_000, 14, "Strengthens bursts."),
    "core": ("Ocean Core", 250_000_000_000, 36_000, 12, "Links different generators."),
    "moon": ("Moon", 1_000_000_000_000, 120_000, 10, "Stronger at high tide."),
    "planet": ("Ocean Planet", 10_000_000_000_000, 800_000, 8, "Opens a new habitat."),
    "hole": (
        "Black Hole",
        100_000_000_000_000,
        5_500_000,
        6,
        "Collects stardust for Pearls.",
    ),
    "universe": (
        "Universe",
        1_000_000_000_000_000,
        35_000_000,
        3,
        "Unlocks cosmic research.",
    ),
}
for key, (name, price, rate, limit, detail) in MACHINES.items():
    SHOP[key] = Upgrade(
        name,
        f"+{rate:,}/s. {detail}",
        "Automation",
        price,
        1.55,
        limit,
        price,
        "explore",
    )

SHOP["pulse"] = Upgrade(
    "Pulse", "Add 1% of production to each tap.", "Tap", 2_000_000, 3.2, 12, 2_000_000
)


@dataclass(frozen=True, slots=True)
class Research:
    name: str
    description: str
    cost: int
    unlock: int
    project: bool = False


RESEARCH = {
    "bulk": Research("Bulk Purchasing", "Unlock Buy 10 and Buy max.", 250, 500),
    "reservoir": Research(
        "Reservoir",
        "+15% production.",
        600,
        2_500,
        True,
    ),
    "surge": Research(
        "Surge",
        "Bank a 45s boost every 2m. Tap to use.",
        600,
        2_500,
        True,
    ),
    "undertow": Research(
        "Undertow",
        "+50% tap power, +10% production.",
        600,
        2_500,
        True,
    ),
    "efficient": Research("Efficient Machinery", "+10% production.", 1_500, 5_000),
    "habitat": Research(
        "Habitat Studies", "+1% for companions in their home area.", 1_200, 5_000
    ),
    "recycle": Research("Recycling", "5% off shop purchases.", 3_000, 10_000),
    "sync": Research(
        "Synchronization",
        "+2% per Shrimp, Crab and Turbine set (max 10).",
        8_000,
        25_000,
    ),
    "sonar": Research("Sonar", "Better odds of finding rare creatures.", 5_000, 25_000),
    "precision": Research(
        "Precision Engineering",
        "Critical taps go from 5× to 7×.",
        12_000,
        30_000,
    ),
    "explore": Research(
        "Deep Sea Exploration",
        "Unlock Octopuses, Whales and Deep Sea Reactors.",
        25_000,
        50_000,
    ),
    "autobuy": Research(
        "Auto Purchasing",
        "Spend up to 10% per tap on automatic purchases.",
        30_000,
        100_000,
    ),
    "vault": Research(
        "Tidal Vault",
        "+10% production after 1 minute away.",
        100_000,
        250_000,
    ),
    "mapping": Research("Cartography", "Find more artifacts.", 180_000, 500_000),
    "nursery": Research("Nursery", "Double creature XP.", 500_000, 1_500_000),
    "hatchery": Research(
        "Hatchery", "Shrimp grow with your fleet.", 1_500_000, 4_000_000
    ),
    "resonance": Research("Resonance", "+10% burst power.", 6_000_000, 20_000_000),
    "helm": Research(
        "Autopilot Helm", "Auto buy twice per tap.", 35_000_000, 100_000_000
    ),
    "network": Research(
        "Reef Network", "+1% per generator type.", 200_000_000, 1_000_000_000
    ),
    "capacitor": Research(
        "Capacitors", "Double Pulse power.", 1_000_000_000, 5_000_000_000
    ),
    "alloy": Research(
        "Pearl Alloy",
        "+10% per restored habitat, up to 50%.",
        5_000_000_000,
        20_000_000_000,
    ),
    "thermal": Research(
        "Thermal Cells", "Vents heat up twice as fast.", 10_000_000_000, 40_000_000_000
    ),
    "current": Research(
        "Deep Current", "+25% on expeditions.", 100_000_000_000, 500_000_000_000
    ),
    "lunar": Research(
        "Lunar Drift",
        "High tides last twice as long.",
        800_000_000_000,
        2_000_000_000_000,
    ),
    "singularity": Research(
        "Singularity", "Double stardust.", 40_000_000_000_000, 150_000_000_000_000
    ),
    "cosmos": Research(
        "Parallel Reefs",
        "Double pre-planet production.",
        450_000_000_000_000,
        1_000_000_000_000_000,
    ),
}


@dataclass(frozen=True, slots=True)
class Skill:
    name: str
    description: str
    kind: str
    costs: tuple[int, ...] = SKILL_COSTS


SKILLS = {
    "strong": Skill("Strong Fingers", "+25% tap power.", "Dexterity"),
    "lucky": Skill("Lucky Strike", "+2% critical chance.", "Dexterity"),
    "heavy": Skill("Heavy Impact", "+0.5× critical multiplier.", "Dexterity"),
    "tempo": Skill("Momentum", "+1s to keep a streak going.", "Dexterity"),
    "multi": Skill("Multitask", "+3% chance of a triple tap.", "Dexterity"),
    "efficiency": Skill("Efficiency", "+10% production.", "Automation"),
    "engineering": Skill("Engineering", "3% off generators.", "Automation"),
    "overclock": Skill(
        "Overclocking",
        "Burst generators fire 10% faster.",
        "Automation",
    ),
    "network": Skill(
        "Cooperation",
        "+10% to Crab and Synchronization bonuses.",
        "Automation",
    ),
    "assembly": Skill(
        "Assembly Line",
        "Start with 1 extra Shrimp.",
        "Automation",
    ),
    "storage": Skill("Storage", "5% off offline time upgrades.", "Endurance"),
    "sleep": Skill(
        "Deep Sleep",
        "+5% production after 1 minute away.",
        "Endurance",
    ),
    "reserve": Skill(
        "Reserve",
        "+5% production after an hour away.",
        "Endurance",
    ),
    "prep": Skill("Preparation", "Start with 10 extra clicks.", "Endurance"),
    "pilot": Skill(
        "Autopilot",
        "1 auto purchase per 10m away. Spend up to 10% total.",
        "Endurance",
        (3,),
    ),
    "knowledge": Skill(
        "Knowledge",
        "Keep 1 research upgrade, most expensive first.",
        "Evolution",
        (2, 4, 8),
    ),
    "inherit": Skill(
        "Inheritance",
        "Keep 1 tap upgrade at level 1, most expensive first.",
        "Evolution",
        (2, 4, 8),
    ),
    "adapt": Skill("Adaptation", "Unlock Undertow.", "Evolution", (3,)),
    "specialize": Skill(
        "Specialization", "Unlock a second project slot.", "Evolution", (8,)
    ),
    "navigation": Skill(
        "Navigation", "Shorter expeditions.", "Exploration", (2, 5, 12, 25, 50)
    ),
    "fortune": Skill(
        "Fortune", "Improve discoveries.", "Exploration", (2, 5, 12, 25, 50)
    ),
    "salvage": Skill(
        "Salvage",
        "Keep 1 level each of Shrimp, Crab and Turbine.",
        "Preservation",
        (8, 24, 72),
    ),
    "coupling": Skill(
        "Coupling",
        "+2% burst power per burst type.",
        "Production",
        (10, 30, 90, 270, 810),
    ),
    "focus": Skill("Focus", "+5% Pulse power.", "Dexterity", (10, 30, 90, 270, 810)),
    "fabrication": Skill(
        "Fabrication",
        "Extra purchase per 10m with Autopilot.",
        "Automation",
        (15, 45, 135),
    ),
    "training": Skill(
        "Training", "+10% to mastery bonuses.", "Mastery", (25, 75, 225, 675, 2025)
    ),
}


@dataclass(frozen=True, slots=True)
class Challenge:
    name: str
    description: str
    goal: int
    points: int = 1


CHALLENGES = {
    "manual": Challenge("By Hand", "Earn 2,500 clicks without generators.", 2_500),
    "idle": Challenge("Hands Off", "Earn 10,000 clicks without tapping.", 10_000),
    "shallow": Challenge("Low Tide", "Earn 25,000 clicks with 15m storage.", 25_000),
    "pacifist": Challenge("Pacifist", "Reach 1M without critical hits.", 1_000_000, 3),
    "minimal": Challenge(
        "Minimalist", "Reach 5M with at most 3 generator types.", 5_000_000, 6
    ),
    "unplugged": Challenge("Unplugged", "Reach 500K without generators.", 500_000, 8),
    "speed": Challenge("Speedrunner", "Earn 500K in 15 minutes.", 500_000, 5),
    "broke": Challenge("Broke", "Reach 500K without research.", 500_000, 4),
    "pony": Challenge(
        "One Trick Pony", "Earn 1M with only Shrimp as generators.", 1_000_000, 6
    ),
    "deep": Challenge("Deep Water", "Reach 10M at half production.", 10_000_000, 8),
    "iron": Challenge("Iron Reef", "Reach 500K with skills disabled.", 500_000, 5),
    "against": Challenge(
        "Against the Tide", "Reach 2M with steeper shop prices.", 2_000_000, 5
    ),
    "perfect": Challenge(
        "Perfectionist",
        "Earn 5M with up to 3 types, no crits and 15m storage.",
        5_000_000,
        12,
    ),
}

ACHIEVEMENTS = {
    "legacy": ("Old School", "Use the original click counter."),
    "tap": ("First Splash", "Tap once."),
    "shrimp": ("Helping Hand", "Own a Shrimp."),
    "workshop": ("Builder", "Choose a workshop project."),
    "million": ("Millionaire", "Earn 1 million lifetime clicks."),
    "fleet": ("Full House", "Own 100 generators in one run."),
    "rebirth": ("New Tide", "Rebirth once."),
    "untouched": ("Bare Bones", "Rebirth without buying tap upgrades."),
    "veteran": ("Deep Diver", "Rebirth 10 times."),
    "champion": ("Reef Champion", "Clear the original three challenges."),
    "naturalist": ("Naturalist", "Complete a habitat collection."),
}

SECRETS = {
    "unemployed": ("Unemployed", "Rebirth without buying generators."),
    "hoarder": ("Hoarder", "Hold 1 million clicks."),
    "balanced": (
        "Perfectly Balanced",
        "Own 10 of each original generator or its maximum.",
    ),
    "unlucky": ("Unlucky", "Miss 100 critical hits in a row."),
    "one_more": ("One More Click", "Rebirth at exactly 500,001 clicks."),
}

# Title, accent colour and required achievement.
COSMETICS = {
    "default": ("Click Reef", "#54b8aa", ""),
    "classic": ("Old School", "#b3a5ff", "legacy"),
    "coral": ("Coral", "#ef837a", "shrimp"),
    "lagoon": ("Lagoon", "#4ca9df", "workshop"),
    "gold": ("Sunken Gold", "#e7ae4f", "million"),
    "pearl": ("Pearl", "#e9c5e1", "rebirth"),
    "abyss": ("Abyss", "#7269bd", "veteran"),
    "prism": ("Reef Champion", "#36cd81", "champion"),
    "kelp": ("Naturalist", "#57bfa1", "naturalist"),
}
