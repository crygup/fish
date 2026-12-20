from __future__ import annotations

import asyncio
import math
import random
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import lru_cache
from itertools import combinations
from typing import TYPE_CHECKING, Optional, Set, Tuple

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils.emojis import (
    sp,
    spB,
    spB2,
    spG,
    spG2,
    spL2,
    spO,
    spO2,
    spP,
    spP2,
    spR2,
    spT,
    spT2,
    spU,
    spW2,
    spY,
    spY2,
)

try:
    import fish_native
except ModuleNotFoundError:
    fish_native = None

if TYPE_CHECKING:
    from extensions.context import Context

TESTING = False  # set to False for production Mudae
MudaeID = 432610292342587392

SPHERE_MAP: dict[int, str] = {
    sp.id: "red",  # type: ignore
    spR2.id: "red",  # type: ignore
    spB.id: "blue",  # type: ignore
    spT.id: "teal",  # type: ignore
    spG.id: "green",  # type: ignore
    spY.id: "yellow",  # type: ignore
    spO.id: "orange",  # type: ignore
    # Alternate emoji pack used by Mudae in some guilds.
    spB2.id: "blue",  # type: ignore
    spT2.id: "teal",  # type: ignore
    spG2.id: "green",  # type: ignore
    spY2.id: "yellow",  # type: ignore
    spO2.id: "orange",  # type: ignore
    # Some Mudae installations use ``spW2`` for the upgraded/red reward
    # sphere in OC as well as OQ.
    spW2.id: "red",  # type: ignore
}

OQ_SPHERE_MAP: dict[int, str] = {
    sp.id: "red",  # type: ignore
    spR2.id: "red",  # type: ignore
    spP.id: "purple",  # type: ignore
    spB.id: "blue",  # type: ignore
    spT.id: "teal",  # type: ignore
    spG.id: "green",  # type: ignore
    spY.id: "yellow",  # type: ignore
    spO.id: "orange",  # type: ignore
    spB2.id: "blue",  # type: ignore
    spT2.id: "teal",  # type: ignore
    spG2.id: "green",  # type: ignore
    spY2.id: "yellow",  # type: ignore
    spO2.id: "orange",  # type: ignore
    spP2.id: "purple",  # type: ignore
    # In OQ, ``spW`` is the red/reward sphere.  It is named differently
    # from the standard red sphere in alternate Mudae emoji packs.
    spW2.id: "red",  # type: ignore
}

# Mudae can install alternate sphere emoji packs.  The alternate custom
# emojis keep the same semantic names but append ``2`` (for example,
# ``spB2`` is still the blue clue).  IDs are guild-specific, so name aliases
# are required in addition to the IDs above.  Keep these maps separate from
# the display emoji objects: the solver only needs to classify the emoji it
# receives and must not try to render a guild's private custom emoji.
_SPHERE_NAME_MAP: dict[str, str] = {
    "sp": "red",
    "spr": "red",
    "spb": "blue",
    "spt": "teal",
    "spg": "green",
    "spy": "yellow",
    "spo": "orange",
    "spp": "purple",
    # Additional sphere types used by the ``$ot`` game.  Mudae can install
    # alternate emoji packs; in those packs the same semantic name is often
    # suffixed with a digit (``spL2``), handled by ``_sphere_color`` below.
    "spw": "rainbow",
    "spl": "light",
    "spd": "dark",
    "spm": "chaos",
    "spc": "chaos",
}
_SPHERE_HIDDEN_NAMES = {"spu"}
_SPHERE_NAME_MAP.update(
    {f"{name}2": color for name, color in tuple(_SPHERE_NAME_MAP.items())}
)
_SPHERE_HIDDEN_NAMES.add("spu2")

# OQ uses the ``spW`` variant for its red/reward sphere.  The same name is
# used by OT for a different rare (rainbow) sphere, so keep the OQ alias
# scoped to the OQ parser instead of changing the shared name map.
_OQ_SPHERE_NAME_MAP = dict(_SPHERE_NAME_MAP)
_OQ_SPHERE_NAME_MAP.update({"spw": "red", "spw2": "red"})

# OC has the same upgraded/red reward variant in some alternate packs.
_OC_SPHERE_NAME_MAP = dict(_SPHERE_NAME_MAP)
_OC_SPHERE_NAME_MAP.update({"spw": "red", "spw2": "red"})

# ``$ot`` may use a different installed emoji pack from ``$oc``/``$oq``.
# Keep the alternate IDs observed in Mudae's payload in this map so a gateway
# event remains classifiable even if Discord omits an emoji name.
OT_SPHERE_MAP: dict[int, str] = {
    **SPHERE_MAP,
    spB2.id: "blue",  # type: ignore
    spO2.id: "orange",  # type: ignore
    spY2.id: "yellow",  # type: ignore
    spL2.id: "light",  # type: ignore
    spG2.id: "green",  # type: ignore
    spT2.id: "teal",  # type: ignore
    spP2.id: "purple",  # type: ignore
    # OT calls this alternate sphere the rainbow/rare reward sphere. Keep
    # this meaning separate from OC/OQ, where the same emoji is red.
    spW2.id: "rainbow",  # type: ignore
}
OT_SPHERE_MAP.update(
    {
        spP.id: "purple",  # type: ignore
    }
)

# The simulator uses the alternate Mudae sphere pack from the supplied
# payload.  Keeping the actual custom emoji objects here prevents a semantic
# colour such as ``light`` from being rendered as an unrelated Unicode circle
# (which the OT parser would correctly reject as an unknown sphere).
OT_SIM_EMOJIS: dict[str, discord.PartialEmoji] = {
    "blue": spB2,
    "orange": spO2,
    "yellow": spY2,
    "light": spL2,
    "green": spG2,
    "teal": spT2,
    "purple": spP2,
}


class UnsupportedSphereEmoji(ValueError):
    """Raised when a Mudae board uses an emoji Fishie cannot classify."""

    def __init__(self, emoji: object):
        self.emoji = _display_sphere_emoji(emoji)
        super().__init__(
            "We don't have this emoji saved: "
            f"{self.emoji}. Please contact the developers in the support "
            "server to have them add it if it's not a custom emoji."
        )


def _sphere_emoji_parts(emoji: object) -> tuple[int | None, str | None, bool]:
    """Return ``(id, name, animated)`` for a raw or discord emoji object."""

    if isinstance(emoji, Mapping):
        raw_id = emoji.get("id")
        raw_name = emoji.get("name")
        animated = bool(emoji.get("animated", False))
    else:
        raw_id = getattr(emoji, "id", None)
        raw_name = getattr(emoji, "name", None)
        animated = bool(getattr(emoji, "animated", False))

    try:
        emoji_id = int(raw_id) if raw_id is not None else None
    except (TypeError, ValueError):
        emoji_id = None
    name = str(raw_name) if raw_name is not None else None
    return emoji_id, name, animated


def _display_sphere_emoji(emoji: object) -> str:
    """Render an unknown emoji for an actionable user-facing error."""

    emoji_id, name, animated = _sphere_emoji_parts(emoji)
    if emoji_id is not None and name:
        prefix = "a" if animated else ""
        return f"<{prefix}:{name}:{emoji_id}>"
    if name:
        return name
    return "(unknown emoji)"


def _component_emoji(emoji: object) -> discord.PartialEmoji | None:
    """Convert a raw component emoji into a reusable custom emoji object."""

    if isinstance(emoji, discord.PartialEmoji):
        return emoji
    if isinstance(emoji, discord.Emoji):
        return discord.PartialEmoji(
            name=emoji.name,
            id=emoji.id,
            animated=emoji.animated,
        )
    emoji_id, name, animated = _sphere_emoji_parts(emoji)
    if emoji_id is None or not name:
        return None
    return discord.PartialEmoji(name=name, id=emoji_id, animated=animated)


def _sphere_color(emoji: object, mapping: Mapping[int, str]) -> tuple[bool, str | None]:
    """Classify a sphere emoji by ID or semantic name.

    The first return value tells callers whether the emoji is known.  A known
    hidden sphere returns ``(True, None)`` and therefore does not become a
    revealed clue.  Unknown emoji are deliberately surfaced instead of
    silently dropping a grid cell, which would make the solver's advice
    unreliable.
    """

    emoji_id, name, _ = _sphere_emoji_parts(emoji)
    if emoji_id is not None:
        color = mapping.get(emoji_id)
        if color is not None:
            return True, color

    normalized_name = name.casefold() if name else None
    if normalized_name in _SPHERE_HIDDEN_NAMES:
        return True, None
    if normalized_name is not None:
        if mapping is OQ_SPHERE_MAP:
            name_map = _OQ_SPHERE_NAME_MAP
        elif mapping is SPHERE_MAP:
            name_map = _OC_SPHERE_NAME_MAP
        else:
            name_map = _SPHERE_NAME_MAP
        color = name_map.get(normalized_name)
        if color is None:
            # Alternate Mudae packs append a numeric suffix to their sphere
            # names (and this has appeared as more than just ``2``).  Strip
            # only trailing digits so unrelated names remain unsupported.
            base_name = re.sub(r"\d+$", "", normalized_name)
            if base_name in _SPHERE_HIDDEN_NAMES:
                return True, None
            color = name_map.get(base_name)
        # OT supports additional rare sphere types that do not have a local
        # emoji constant in ``utils.emojis``.  Its parser passes the dedicated
        # ``OT_SPHERE_MAP`` so those semantic names remain accepted without
        # making OC/OQ silently accept an unsupported colour.
        if color is not None and (
            color in mapping.values() or mapping is OT_SPHERE_MAP
        ):
            return True, color
    return False, None


GRID_SIZE = 5
CENTER = 12
OQ_TARGET_TOTAL = 4
OQ_PURPLES_BEFORE_RED = 3
OQ_MAX_CLICKS = 7
OQ_INITIAL_MOVES = (6, 16, 8, 18)
OQ_CLUE_VALUES = {
    "blue": 0,
    "teal": 1,
    "green": 2,
    "yellow": 3,
    "orange": 4,
}


def _oq_clicks_used(revealed: dict[int, str]) -> int:
    """Count only non-target clicks toward OQ's seven-click limit."""
    return sum(color in OQ_CLUE_VALUES for color in revealed.values())


def _to_rc(idx: int) -> Tuple[int, int]:
    """Convert linear index to (row, col)."""
    return divmod(idx, GRID_SIZE)


def _from_rc(row: int, col: int) -> int:
    """Convert (row, col) to linear index."""
    return row * GRID_SIZE + col


def _oq_neighbors(position: int) -> Tuple[int, ...]:
    row, column = _to_rc(position)
    neighbors = []
    for row_offset in range(-1, 2):
        for column_offset in range(-1, 2):
            if row_offset == 0 and column_offset == 0:
                continue
            neighbor_row = row + row_offset
            neighbor_column = column + column_offset
            if 0 <= neighbor_row < GRID_SIZE and 0 <= neighbor_column < GRID_SIZE:
                neighbors.append(_from_rc(neighbor_row, neighbor_column))
    return tuple(neighbors)


def _same_row(a: int, b: int) -> bool:
    return a // GRID_SIZE == b // GRID_SIZE


def _same_col(a: int, b: int) -> bool:
    return a % GRID_SIZE == b % GRID_SIZE


def _same_diag(a: int, b: int) -> bool:
    ar, ac = _to_rc(a)
    br, bc = _to_rc(b)
    return abs(ar - br) == abs(ac - bc)


def _adjacent(a: int, b: int) -> bool:
    ar, ac = _to_rc(a)
    br, bc = _to_rc(b)
    return max(abs(ar - br), abs(ac - bc)) == 1


OQ_NEIGHBORS = tuple(
    _oq_neighbors(position) for position in range(GRID_SIZE * GRID_SIZE)
)


_OQ_MASKS = tuple(sum(1 << cell for cell in row) for row in OQ_NEIGHBORS)


def _oq_counts(
    targets: set[int], unknown: list[int], revealed: dict[int, str]
) -> list[list[int]]:
    """Histogram per cell: zero to four adjacent targets, or a direct hit."""
    fixed = sum(1 << pos for pos in targets)
    clues = [
        (_OQ_MASKS[pos], OQ_CLUE_VALUES[colour])
        for pos, colour in revealed.items()
        if colour in OQ_CLUE_VALUES
    ]
    if fish_native is not None:
        return fish_native.oq_counts(
            fixed, sum(1 << pos for pos in unknown), clues, _OQ_MASKS
        )

    counts = [[0] * 6 for _ in _OQ_MASKS]
    for selected in combinations(unknown, OQ_TARGET_TOTAL - len(targets)):
        mask = fixed | sum(1 << pos for pos in selected)
        if all((mask & neighbors).bit_count() == n for neighbors, n in clues):
            for pos in unknown:
                outcome = (
                    5 if mask & (1 << pos) else (mask & _OQ_MASKS[pos]).bit_count()
                )
                counts[pos][outcome] += 1
    return counts


def _oq_best_clicks(revealed: dict[int, str]) -> list[int]:
    """Return up to four equally ranked next clicks for an OQ board."""
    if not revealed:
        return list(OQ_INITIAL_MOVES)

    targets = {
        position for position, color in revealed.items() if color in {"purple", "red"}
    }
    purple_count = sum(color == "purple" for color in revealed.values())
    clicks_used = _oq_clicks_used(revealed)
    if (
        len(targets) >= OQ_TARGET_TOTAL
        or "red" in revealed.values()
        or purple_count >= OQ_PURPLES_BEFORE_RED
        or clicks_used >= OQ_MAX_CLICKS
    ):
        return []

    unknown = [pos for pos in range(GRID_SIZE**2) if pos not in revealed]
    if not unknown:
        return []
    counts = _oq_counts(targets, unknown, revealed)
    total = sum(counts[unknown[0]])
    if not total:
        return []
    frequencies = {pos: counts[pos][5] for pos in unknown}
    guaranteed = [
        position for position, frequency in frequencies.items() if frequency == total
    ]
    if guaranteed:
        return sorted(
            guaranteed,
            key=lambda position: (-len(OQ_NEIGHBORS[position]), position),
        )[:4]

    ranked: list[Tuple[int, float, float, float]] = []
    for position in unknown:
        entropy = 0.0
        for count in counts[position]:
            if count:
                probability = count / total
                entropy -= probability * math.log2(probability)

        target_chance = frequencies[position] / total
        score = entropy + target_chance * 1.5
        ranked.append((position, score, target_chance, entropy))

    best_score = max(score for _, score, _, _ in ranked)
    tied = [
        entry
        for entry in ranked
        if math.isclose(entry[1], best_score, rel_tol=0.0, abs_tol=1e-9)
    ]
    best_target_chance = max(target_chance for _, _, target_chance, _ in tied)
    return [
        position
        for position, _, _, _ in sorted(
            (
                entry
                for entry in tied
                if math.isclose(entry[2], best_target_chance, rel_tol=0.0, abs_tol=1e-9)
            ),
            key=lambda entry: (-entry[3], entry[0]),
        )[:4]
    ]


# ``$ot`` (Ouro Trace) places one straight ``ship`` for each non-blue sphere
# colour.  The fixed ships are teal (length four), green and yellow (length
# three), while all remaining colours are length-two ships.  The rest of the
# board is blue.  Enumerating line placements gives us a conservative answer
# to the useful question for a player: which covered cells are guaranteed not
# to be blue (free), and which are guaranteed blue (cost a click).
OT_COMMON_SHIPS: tuple[tuple[str, int], ...] = (
    ("teal", 4),
    ("green", 3),
    ("yellow", 3),
)
OT_BOARD_MASK = (1 << (GRID_SIZE * GRID_SIZE)) - 1
OT_COLOR_COUNT_RE = re.compile(
    r"number\s+of\s+different\s+colors?\s*:\s*" r"(?:\*\*)?(\d+)(?:\*\*)?",
    re.I,
)


@lru_cache(maxsize=8)
def _ot_line_masks(length: int) -> tuple[int, ...]:
    """Return horizontal and vertical contiguous masks of ``length``."""

    if length <= 0 or length > GRID_SIZE:
        return ()
    masks: list[int] = []
    for row in range(GRID_SIZE):
        for column in range(GRID_SIZE - length + 1):
            mask = 0
            for offset in range(length):
                mask |= 1 << _from_rc(row, column + offset)
            masks.append(mask)
    for column in range(GRID_SIZE):
        for row in range(GRID_SIZE - length + 1):
            mask = 0
            for offset in range(length):
                mask |= 1 << _from_rc(row + offset, column)
            masks.append(mask)
    return tuple(masks)


def _ot_required_masks(
    revealed_items: tuple[tuple[int, str], ...],
) -> tuple[dict[str, int], int]:
    """Build per-colour required-cell masks and the revealed blue mask."""

    required: dict[str, int] = {}
    blue_mask = 0
    for position, colour in revealed_items:
        if colour == "blue":
            blue_mask |= 1 << position
        else:
            required[colour] = required.get(colour, 0) | (1 << position)
    return required, blue_mask


@lru_cache(maxsize=256)
def _ot_layout_statistics(
    number_colors: int,
    revealed_items: tuple[tuple[int, str], ...],
) -> tuple[int, tuple[int, ...], bool]:
    """Count all compatible layouts, without a traversal-order cutoff."""
    empty = (0,) * (GRID_SIZE**2)
    if not 6 <= number_colors <= 9 or any(not 0 <= i < 25 for i, _ in revealed_items):
        return 0, empty, True

    required, blue_mask = _ot_required_masks(revealed_items)
    named = dict(OT_COMMON_SHIPS)
    for colour in required:
        named.setdefault(colour, 2)
    rares = number_colors - 1 - len(named)
    if rares < 0:
        return 0, empty, True

    # A tag identifies a named line. Tag zero is any unseen rare colour;
    # counting these as identical avoids counting permutations of unseen names.
    nonblue = sum(required.values())
    starts: list[list[tuple[int, int]]] = [[] for _ in empty]
    for index, (colour, length) in enumerate(named.items()):
        own = required.get(colour, 0)
        for mask in _ot_line_masks(length):
            if mask & (blue_mask | nonblue) == own:
                starts[(mask & -mask).bit_length() - 1].append((mask, 1 << index))
    if rares:
        for mask in _ot_line_masks(2):
            if not mask & (blue_mask | nonblue):
                starts[(mask & -mask).bit_length() - 1].append((mask, 0))

    tags = (1 << len(named)) - 1
    if fish_native is not None:
        count, blue = fish_native.ot_counts(starts, nonblue, tags, rares)
        return count, tuple(blue), True

    # Local Python-only installs use the same recurrence. Always decide the
    # first free cell next, so a layout can only be reached in one order.
    @lru_cache(maxsize=None)
    def solve(free: int, left: int, unseen: int) -> tuple[int, tuple[int, ...]]:
        if not free:
            return int(not left and not unseen), empty
        bit = free & -free
        pos = bit.bit_length() - 1
        total, counts = (0, empty) if nonblue & bit else solve(free ^ bit, left, unseen)
        blue_counts = list(counts)
        blue_counts[pos] = total
        for line, tag in starts[pos]:
            if free & line != line or not (left & tag if tag else unseen):
                continue
            n, sub = solve(free ^ line, left ^ tag, unseen - int(not tag))
            if n:
                total += n
                for i, value in enumerate(sub):
                    blue_counts[i] += value
        return total, tuple(blue_counts)

    try:
        count, counts = solve(OT_BOARD_MASK, tags, rares)
        return count, counts, True
    finally:
        solve.cache_clear()


def _ot_recommendations(
    revealed: dict[int, str], number_colors: int
) -> tuple[set[int], set[int], list[int], dict[int, float], bool]:
    """Return safe cells, dangerous cells, ranked moves and blue probabilities."""

    revealed_items = tuple(
        sorted(
            (int(position), str(colour).casefold())
            for position, colour in revealed.items()
        )
    )
    layouts, blue_counts, complete = _ot_layout_statistics(
        number_colors, revealed_items
    )
    unknown = set(range(GRID_SIZE * GRID_SIZE)) - set(revealed)
    if not layouts:
        return set(), set(), [], {}, complete

    probabilities = {position: blue_counts[position] / layouts for position in unknown}
    safe = {position for position in unknown if blue_counts[position] == 0}
    danger = {position for position in unknown if blue_counts[position] == layouts}
    # Never offer a cell that is provably blue as a recommendation.  When all
    # remaining cells are forced blue there simply is no useful click to show.
    candidates = safe if safe else unknown - danger
    if not candidates:
        return safe, danger, [], probabilities, complete
    lowest_blue_count = min(blue_counts[position] for position in candidates)
    ranked = sorted(
        position
        for position in candidates
        if blue_counts[position] == lowest_blue_count
    )
    return safe, danger, ranked, probabilities, complete


def _ot_color_count(content: str) -> int | None:
    """Extract the OT palette size from Mudae's explanatory message."""

    match = OT_COLOR_COUNT_RE.search(content or "")
    return int(match.group(1)) if match else None


def _ot_random_layout(
    number_colors: int = 6, *, rng: random.Random | None = None
) -> dict[int, str]:
    """Generate a valid OT board for ``simot``."""

    number_colors = min(9, max(6, int(number_colors)))
    chooser = rng.choice if rng is not None else random.choice
    rare_names = ("orange", "light", "purple", "rainbow", "dark", "chaos")
    rare_names = list(rare_names[: number_colors - 4])
    line_specs = list(OT_COMMON_SHIPS) + [(colour, 2) for colour in rare_names]
    lines_by_length = {length: _ot_line_masks(length) for _, length in line_specs}
    for _attempt in range(500):
        occupied = 0
        layout: dict[int, str] = {}
        for colour, length in line_specs:
            available = [
                mask for mask in lines_by_length[length] if not mask & occupied
            ]
            if not available:
                break
            mask = chooser(available)
            occupied |= mask
            for position in range(GRID_SIZE * GRID_SIZE):
                if mask & (1 << position):
                    layout[position] = colour
        else:
            for position in range(GRID_SIZE * GRID_SIZE):
                layout.setdefault(position, "blue")
            return layout
    # The fallback is deterministic and still satisfies the line constraints;
    # this path is practically unreachable with a 5x5 board.
    layout = {}
    occupied = 0
    for colour, length in line_specs:
        for mask in lines_by_length[length]:
            if mask & occupied:
                continue
            occupied |= mask
            for position in range(GRID_SIZE * GRID_SIZE):
                if mask & (1 << position):
                    layout[position] = colour
            break
    for position in range(GRID_SIZE * GRID_SIZE):
        layout.setdefault(position, "blue")
    return layout


def _possible_red_positions(revealed: dict[int, str]) -> Set[int]:
    """Given {position: color} for revealed spheres, return the set of
    positions where the red sphere could still be."""
    candidates: Set[int] = set(range(GRID_SIZE * GRID_SIZE))
    candidates.discard(CENTER)

    for pos, color in revealed.items():
        if color == "red":
            return {pos}  # found it
        elif color == "orange":
            candidates &= {p for p in candidates if _adjacent(p, pos)}
        elif color == "yellow":
            candidates &= {p for p in candidates if _same_diag(p, pos)}
        elif color == "green":
            candidates &= {
                p for p in candidates if _same_row(p, pos) or _same_col(p, pos)
            }
        elif color == "teal":
            candidates &= {
                p
                for p in candidates
                if _same_row(p, pos) or _same_col(p, pos) or _same_diag(p, pos)
            }
        elif color == "blue":
            candidates -= {
                p
                for p in candidates
                if _same_row(p, pos) or _same_col(p, pos) or _same_diag(p, pos)
            }

    # Remove already-revealed positions
    candidates -= set(revealed)
    return candidates


def _best_next_click(revealed: dict[int, str]) -> Optional[int]:
    """Pick the unrevealed position that maximally narrows red possibilities,
    or after red is found, maximizes score from remaining high-value spheres."""
    max_counts = {"orange": 2, "yellow": 3, "green": 4}
    remaining: dict[str, int] = {}
    for color, count in max_counts.items():
        remaining[color] = count - sum(1 for c in revealed.values() if c == color)

    unrevealed = [
        p for p in range(GRID_SIZE * GRID_SIZE) if p not in revealed and p != CENTER
    ]
    if not unrevealed:
        return None

    red_pos = next((p for p, c in revealed.items() if c == "red"), None)

    if red_pos is not None:
        # Red found, score unrevealed cells by their likely color value
        # Priority: orange (adjacent) > yellow (diag, not adj) > green (row/col, not diag) > teal (row/col/diag) > blue (none)

        def _score(pos: int) -> int:
            adj = _adjacent(pos, red_pos)
            diag = _same_diag(pos, red_pos)
            rowcol = _same_row(pos, red_pos) or _same_col(pos, red_pos)

            if adj and remaining.get("orange", 0) > 0:
                return 50  # likely orange
            if diag and not adj and remaining.get("yellow", 0) > 0:
                return 40  # likely yellow
            if rowcol and not diag and remaining.get("green", 0) > 0:
                return 30  # likely green
            if rowcol or diag:
                return 20  # teal
            return 10  # blue

        return max(unrevealed, key=_score)

    # Red not yet found, original minimax logic
    if not revealed:
        return 16  # optimal starting move: row 4, column 2
    candidates = _possible_red_positions(revealed)
    if not candidates:
        return None
    if len(candidates) == 1:
        return next(iter(candidates))

    unrevealed_candidates = [p for p in unrevealed if p in candidates]
    if not unrevealed_candidates:
        return None

    possible_colors = ["teal", "blue"]
    for color, count in remaining.items():
        if count > 0:
            possible_colors.append(color)
    if sum(1 for c in revealed.values() if c == "red") == 0:
        possible_colors.append("red")

    best_pos = None
    best_worst = len(candidates)

    for pos in unrevealed_candidates:
        max_remaining = 0
        for test_color in possible_colors:
            test = {**revealed, pos: test_color}
            remaining_count = len(_possible_red_positions(test))
            max_remaining = max(max_remaining, remaining_count)
        if max_remaining < best_worst:
            best_worst = max_remaining
            best_pos = pos

    return best_pos


class SphereView(discord.ui.View):
    """5x5 button grid showing sphere chest state."""

    message: Optional[discord.Message]

    def __init__(
        self,
        ctx: Context,
        revealed: dict[int, str],
        recommendation: Optional[int],
        *,
        unknown_positions: set[int] | None = None,
        disabled: bool = False,
    ):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.revealed = revealed
        self.recommendation = recommendation
        self.unknown_positions = set(unknown_positions or ())
        self.disabled = disabled
        self.message = None
        self._build()

    async def _recommendation_click(self, interaction: discord.Interaction) -> None:
        if self.recommendation is None:
            await interaction.response.defer()
            return
        row, col = _to_rc(self.recommendation)
        await interaction.response.send_message(
            f"Click button at **row {row + 1}, column {col + 1}** "
            "on the Mudae message above.",
            ephemeral=True,
        )

    def _build(self) -> None:
        self.clear_items()
        emoji_map = {
            "red": sp,
            "orange": spO,
            "yellow": spY,
            "green": spG,
            "teal": spT,
            "blue": spB,
        }
        hidden = spU
        for idx in range(GRID_SIZE * GRID_SIZE):
            row = idx // GRID_SIZE
            if idx in self.unknown_positions:
                # Leave an unsupported Mudae emoji blank instead of replacing
                # it with a potentially misleading clue.  Once an unknown is
                # seen the entire recommendation grid is disabled by the
                # caller until the missing emoji is added to our catalogue.
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    label="\u200b",
                    emoji=None,
                    disabled=True,
                    row=row,
                )
            elif idx in self.revealed:
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.blurple,
                    emoji=emoji_map[self.revealed[idx]],
                    disabled=True,
                    row=row,
                )
            elif idx == self.recommendation and not self.disabled:
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.green,
                    emoji=hidden,
                    disabled=False,
                    row=row,
                )
                btn.callback = self._recommendation_click
            else:
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    emoji=hidden,
                    disabled=True,
                    row=row,
                )
                btn.callback = self._recommendation_click
            if not btn.callback:
                btn.callback = self._recommendation_click
            self.add_item(btn)


class SphereQView(discord.ui.View):
    """5x5 OQ grid showing revealed colors and recommended clicks."""

    message: Optional[discord.Message]

    def __init__(
        self,
        ctx: Context,
        revealed: dict[int, str],
        recommendations: list[int],
        *,
        unknown_positions: set[int] | None = None,
        disabled: bool = False,
    ):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.revealed = revealed
        self.recommendations = recommendations
        self.unknown_positions = set(unknown_positions or ())
        self.disabled = disabled
        self.message = None
        self._build()

    async def _send_location(
        self, interaction: discord.Interaction, position: int
    ) -> None:
        row, column = _to_rc(position)
        await interaction.response.send_message(
            f"Click button at **row {row + 1}, column {column + 1}** "
            "on the Mudae message above.",
            ephemeral=True,
        )

    def _recommendation_callback(self, position: int):
        async def callback(interaction: discord.Interaction) -> None:
            await self._send_location(interaction, position)

        return callback

    def _build(self) -> None:
        self.clear_items()
        emoji_map = {
            "red": sp,
            "purple": spP,
            "orange": spO,
            "yellow": spY,
            "green": spG,
            "teal": spT,
            "blue": spB,
        }
        recommended = set(self.recommendations)
        for position in range(GRID_SIZE * GRID_SIZE):
            row = position // GRID_SIZE
            if position in self.unknown_positions:
                # Do not render an emoji we cannot classify.  The disabled
                # blank button keeps the 5x5 board aligned while the error is
                # shown on the solver message.
                button = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    label="\u200b",
                    emoji=None,
                    disabled=True,
                    row=row,
                )
            elif position in self.revealed:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.blurple,
                    emoji=emoji_map[self.revealed[position]],
                    disabled=True,
                    row=row,
                )
            elif position in recommended and not self.disabled:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.green,
                    emoji=spU,
                    disabled=False,
                    row=row,
                )
                button.callback = self._recommendation_callback(position)
            else:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    emoji=spU,
                    disabled=True,
                    row=row,
                )
            self.add_item(button)


class SphereOTView(discord.ui.View):
    """5x5 OT board with conservative safe/danger recommendations."""

    message: Optional[discord.Message]

    def __init__(
        self,
        ctx: Context,
        revealed: dict[int, str],
        safe_positions: set[int],
        danger_positions: set[int],
        recommendations: list[int],
        *,
        unknown_positions: set[int] | None = None,
        disabled: bool = False,
        emoji_overrides: Mapping[int, object] | None = None,
    ):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.revealed = revealed
        self.safe_positions = set(safe_positions)
        self.danger_positions = set(danger_positions)
        self.recommendations = list(recommendations)
        self.unknown_positions = set(unknown_positions or ())
        self.disabled = disabled
        self.emoji_overrides = {
            int(position): partial
            for position, emoji in (emoji_overrides or {}).items()
            if (partial := _component_emoji(emoji)) is not None
        }
        self.message = None
        self._build()

    async def _send_location(
        self, interaction: discord.Interaction, position: int
    ) -> None:
        row, column = _to_rc(position)
        await interaction.response.send_message(
            f"Click button at **row {row + 1}, column {column + 1}** "
            "on the Mudae message above.",
            ephemeral=True,
        )

    def _callback(self, position: int):
        async def callback(interaction: discord.Interaction) -> None:
            await self._send_location(interaction, position)

        return callback

    @staticmethod
    def _emoji_for_colour(colour: str):
        # Most installations use the IDs already present in utils.emojis.  A
        # Light sphere ID is included for the alternate pack in the supplied
        # OT payload.  The helper deliberately has no Unicode fallback: OT
        # boards use Mudae's custom sphere artwork, and a plain Unicode circle
        # would misrepresent a clue.  Guild-specific variants are supplied via
        # ``emoji_overrides`` when parsing the source message.
        emoji = {
            # The OT helper follows the alternate pack used by Mudae in the
            # supplied board.  Using those exact IDs also makes ``simot``
            # behave like a real Mudae game instead of mixing in Unicode.
            "orange": OT_SIM_EMOJIS["orange"],
            "yellow": OT_SIM_EMOJIS["yellow"],
            "green": OT_SIM_EMOJIS["green"],
            "teal": OT_SIM_EMOJIS["teal"],
            "blue": OT_SIM_EMOJIS["blue"],
            "light": OT_SIM_EMOJIS["light"],
            # These variants are present in other Mudae installations where
            # the source message carries a raw emoji override.  The base
            # constants remain useful for tests and older boards.
            "red": sp,
            "purple": spP,
        }.get(colour)
        return emoji

    def _build(self) -> None:
        self.clear_items()
        recommended = set(self.recommendations)
        # Keep every green recommendation actionable.  Using ``or`` here
        # discarded ranked recommendations whenever an exact-safe set was
        # present, leaving some green buttons disabled by the final guard.
        clickable = self.safe_positions | recommended
        for position in range(GRID_SIZE * GRID_SIZE):
            row = position // GRID_SIZE
            if position in self.unknown_positions:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    label="\u200b",
                    emoji=None,
                    disabled=True,
                    row=row,
                )
            elif position in self.revealed:
                emoji = self.emoji_overrides.get(position) or self._emoji_for_colour(
                    self.revealed[position]
                )
                if emoji is None:
                    # The parser can classify a rare sphere by its semantic
                    # name even when no local constant exists.  Preserve the
                    # board shape without introducing a non-Mudae emoji;
                    # callers normally provide the raw emoji override.
                    button = discord.ui.Button(
                        style=discord.ButtonStyle.grey,
                        label="\u200b",
                        disabled=True,
                        row=row,
                    )
                    self.add_item(button)
                    continue
                button = discord.ui.Button(
                    style=discord.ButtonStyle.blurple,
                    emoji=emoji,
                    disabled=True,
                    row=row,
                )
            elif position in self.danger_positions:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.red,
                    emoji=spU,
                    disabled=True,
                    row=row,
                )
            elif position in self.safe_positions:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.green,
                    emoji=spU,
                    disabled=self.disabled,
                    row=row,
                )
                if not self.disabled:
                    button.callback = self._callback(position)
            elif position in recommended:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.green,
                    emoji=spU,
                    disabled=self.disabled,
                    row=row,
                )
                if not self.disabled:
                    button.callback = self._callback(position)
            else:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.grey,
                    emoji=spU,
                    disabled=True,
                    row=row,
                )
            # If there are no exact safe cells, the ranked recommendations are
            # the only useful actions.  Keep all other cells visibly neutral.
            if position not in clickable and position not in self.revealed:
                button.disabled = True
            self.add_item(button)


OC_TEXT = "You can click **5** times on the buttons below"
OQ_TEXT = "You can click **7** times on the buttons below"
OT_TEXT = "You can click **4** times on the buttons below"


class SphereCog(Cog):
    """Mudae sphere chest solver."""

    @contextmanager
    def _board_edits(self, message_id: int) -> Iterator[asyncio.Queue[list]]:
        """Listen before solving or sending; newer full grids supersede older ones."""
        edits: asyncio.Queue[list] = asyncio.Queue(maxsize=1)

        async def receive(event: discord.RawMessageUpdateEvent) -> None:
            if event.message_id != message_id:
                return
            components = event.data.get("components")
            if not components:
                return
            if edits.full():
                edits.get_nowait()
            edits.put_nowait(components)

        self.bot.add_listener(receive, "on_raw_message_edit")
        try:
            yield edits
        finally:
            self.bot.remove_listener(receive, "on_raw_message_edit")

    def _parse_sphere_components_tolerant(
        self, components: list
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OC gateway update while retaining unknown cell positions."""
        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        idx = 0
        found_any = False
        for action_row in components:
            for child in action_row.get("components", []):
                found_any = True
                emoji = child.get("emoji")
                if emoji:
                    known, color = _sphere_color(emoji, SPHERE_MAP)
                    if not known:
                        unknown[idx] = emoji
                    elif color:
                        revealed[idx] = color
                idx += 1
        return (revealed if found_any else None), unknown

    def _parse_sphere_components(self, components: list) -> Optional[dict[int, str]]:
        """Parse revealed spheres from raw component data (gateway event)."""
        revealed, unknown = self._parse_sphere_components_tolerant(components)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    def _parse_sphere_message_tolerant(
        self, message: discord.Message
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OC message while retaining unknown cell positions."""
        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        idx = 0
        found_any = False
        for action_row in message.components:
            if not isinstance(action_row, discord.ActionRow):
                continue
            for child in action_row.children:
                if not isinstance(child, discord.Button):
                    continue
                found_any = True
                if child.emoji:
                    known, color = _sphere_color(child.emoji, SPHERE_MAP)
                    if not known:
                        unknown[idx] = child.emoji
                    elif color:
                        revealed[idx] = color
                idx += 1
        return (revealed if found_any else None), unknown

    def _parse_sphere_message(
        self, message: discord.Message
    ) -> Optional[dict[int, str]]:
        """Parse a Mudae sphere chest message from its discord.Message components."""
        revealed, unknown = self._parse_sphere_message_tolerant(message)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    def _parse_oq_components_tolerant(
        self, components: list
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OQ gateway update while retaining unknown cell positions."""
        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        position = 0
        found_any = False
        for action_row in components:
            for child in action_row.get("components", []):
                found_any = True
                emoji = child.get("emoji")
                if emoji:
                    known, color = _sphere_color(emoji, OQ_SPHERE_MAP)
                    if not known:
                        unknown[position] = emoji
                    elif color:
                        revealed[position] = color
                position += 1
        return (revealed if found_any else None), unknown

    def _parse_oq_components(self, components: list) -> Optional[dict[int, str]]:
        """Parse an OQ board from raw gateway component data."""
        revealed, unknown = self._parse_oq_components_tolerant(components)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    def _parse_oq_message_tolerant(
        self, message: discord.Message
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OQ message while retaining unknown cell positions."""
        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        position = 0
        found_any = False
        for action_row in message.components:
            if not isinstance(action_row, discord.ActionRow):
                continue
            for child in action_row.children:
                if not isinstance(child, discord.Button):
                    continue
                found_any = True
                if child.emoji:
                    known, color = _sphere_color(child.emoji, OQ_SPHERE_MAP)
                    if not known:
                        unknown[position] = child.emoji
                    elif color:
                        revealed[position] = color
                position += 1
        return (revealed if found_any else None), unknown

    def _parse_oq_message(self, message: discord.Message) -> Optional[dict[int, str]]:
        """Parse an OQ board from a cached Discord message."""
        revealed, unknown = self._parse_oq_message_tolerant(message)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    def _parse_ot_components_with_emojis(self, components: list) -> tuple[
        Optional[dict[int, str]],
        dict[int, object],
        dict[int, discord.PartialEmoji],
    ]:
        """Parse an OT gateway update and retain source custom emojis."""

        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        emoji_overrides: dict[int, discord.PartialEmoji] = {}
        position = 0
        found_any = False
        for action_row in components:
            for child in action_row.get("components", []):
                found_any = True
                emoji = child.get("emoji")
                if emoji:
                    known, colour = _sphere_color(emoji, OT_SPHERE_MAP)
                    if not known:
                        unknown[position] = emoji
                    elif colour:
                        revealed[position] = colour
                        if (partial := _component_emoji(emoji)) is not None:
                            emoji_overrides[position] = partial
                position += 1
        return (revealed if found_any else None), unknown, emoji_overrides

    def _parse_ot_components_tolerant(
        self, components: list
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OT gateway update while retaining unknown cell positions."""

        revealed, unknown, _emoji_overrides = self._parse_ot_components_with_emojis(
            components
        )
        return revealed, unknown

    def _parse_ot_components(self, components: list) -> Optional[dict[int, str]]:
        """Parse an OT board from raw gateway component data."""

        revealed, unknown = self._parse_ot_components_tolerant(components)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    def _parse_ot_message_with_emojis(self, message: discord.Message) -> tuple[
        Optional[dict[int, str]],
        dict[int, object],
        dict[int, discord.PartialEmoji],
    ]:
        """Parse a cached OT board and retain source custom emojis."""

        revealed: dict[int, str] = {}
        unknown: dict[int, object] = {}
        emoji_overrides: dict[int, discord.PartialEmoji] = {}
        position = 0
        found_any = False
        for action_row in message.components:
            if not isinstance(action_row, discord.ActionRow):
                continue
            for child in action_row.children:
                if not isinstance(child, discord.Button):
                    continue
                found_any = True
                if child.emoji:
                    known, colour = _sphere_color(child.emoji, OT_SPHERE_MAP)
                    if not known:
                        unknown[position] = child.emoji
                    elif colour:
                        revealed[position] = colour
                        if (partial := _component_emoji(child.emoji)) is not None:
                            emoji_overrides[position] = partial
                position += 1
        return (revealed if found_any else None), unknown, emoji_overrides

    def _parse_ot_message_tolerant(
        self, message: discord.Message
    ) -> tuple[Optional[dict[int, str]], dict[int, object]]:
        """Parse an OT board from a cached Discord message."""

        revealed, unknown, _emoji_overrides = self._parse_ot_message_with_emojis(
            message
        )
        return revealed, unknown

    def _parse_ot_message(self, message: discord.Message) -> Optional[dict[int, str]]:
        """Parse an OT board from a cached Discord message."""

        revealed, unknown = self._parse_ot_message_tolerant(message)
        if unknown:
            raise UnsupportedSphereEmoji(next(iter(unknown.values())))
        return revealed

    @staticmethod
    def _components_finished(components: list) -> bool:
        """Return whether every button in a gateway update is disabled."""

        found = False
        for action_row in components:
            for child in action_row.get("components", []):
                found = True
                if not child.get("disabled", False):
                    return False
        return found

    @commands.command(name="ot", aliases=("spheret",))
    @commands.guild_only()
    async def sphere_ot(self, ctx: Context):
        """Show safe and dangerous moves for a Mudae ``$ot`` game."""

        await self._run_sphere_ot(ctx)

    async def _run_sphere_ot(self, ctx: Context) -> None:
        """Find the latest Mudae OT board and display recommendations."""

        # A slash command must be acknowledged before solving a fresh board;
        # the first-click search is intentionally done off the event loop.
        if getattr(ctx, "interaction", None) is not None:
            try:
                await ctx.defer()
            except discord.InteractionResponded:
                pass

        if not self.bot.user:
            raise commands.BadArgument("Bot not fully loaded, please wait.")

        target_ids = {self.bot.user.id, MudaeID}
        mudae_msg: Optional[discord.Message] = None
        colour_count: int | None = None
        async for message in ctx.channel.history(limit=12):
            if message.author.id not in target_ids or not message.components:
                continue
            if OT_TEXT not in (message.content or ""):
                continue
            parsed_count = _ot_color_count(message.content or "")
            if parsed_count is None:
                continue
            mudae_msg = message
            colour_count = parsed_count
            break

        if not mudae_msg or colour_count is None:
            raise commands.BadArgument(
                "No OT sphere game found. Run `$ot` first, then try again."
            )
        if not 6 <= colour_count <= 9:
            raise commands.BadArgument(
                "This OT game uses an unsupported number of sphere colors "
                f"({colour_count}; expected 6–9)."
            )

        revealed, unknown, emoji_overrides = self._parse_ot_message_with_emojis(
            mudae_msg
        )
        if revealed is None:
            raise commands.BadArgument("Could not parse the OT sphere grid.")

        await self._show_board(
            ctx,
            mudae_msg,
            revealed,
            unknown,
            colour_count=colour_count,
            emoji_overrides=emoji_overrides,
        )

    async def _show_board(
        self,
        ctx: Context,
        mudae_msg: discord.Message,
        revealed: dict[int, str],
        unknown: dict[int, object],
        *,
        colour_count: int | None = None,
        emoji_overrides: Mapping[int, object] | None = None,
    ) -> None:
        """Follow one OT (palette supplied) or OQ game through its final edit."""
        finished = all(
            child.disabled
            for row in mudae_msg.components
            if isinstance(row, discord.ActionRow)
            for child in row.children
            if isinstance(child, discord.Button)
        )
        with self._board_edits(mudae_msg.id) as edits:
            message = None
            while True:
                if colour_count is None:
                    finished = (
                        finished
                        or "red" in revealed.values()
                        or _oq_clicks_used(revealed) >= OQ_MAX_CLICKS
                    )
                disabled = finished or bool(unknown)
                error = (
                    str(UnsupportedSphereEmoji(next(iter(unknown.values()))))
                    if unknown
                    else None
                )
                recommendations: list[int] = []
                if colour_count is not None:
                    safe: set[int] = set()
                    danger: set[int] = set()
                    if not disabled:
                        safe, danger, recommendations, _, _ = await asyncio.to_thread(
                            _ot_recommendations, revealed, colour_count
                        )
                    view = SphereOTView(
                        ctx,
                        revealed,
                        safe,
                        danger,
                        recommendations,
                        unknown_positions=set(unknown),
                        disabled=disabled,
                        emoji_overrides=emoji_overrides,
                    )
                else:
                    if not disabled:
                        recommendations = await asyncio.to_thread(
                            _oq_best_clicks, revealed
                        )
                    view = SphereQView(
                        ctx,
                        revealed,
                        recommendations,
                        unknown_positions=set(unknown),
                        disabled=disabled,
                    )

                if message is None:
                    message = await ctx.send(content=error, view=view)
                else:
                    try:
                        await message.edit(content=error, view=view)
                    except discord.HTTPException:
                        return
                if disabled:
                    return

                while True:
                    try:
                        components = await asyncio.wait_for(edits.get(), timeout=120)
                    except TimeoutError:
                        return
                    if colour_count is not None:
                        board, unknown, emojis = self._parse_ot_components_with_emojis(
                            components
                        )
                    else:
                        board, unknown = self._parse_oq_components_tolerant(components)
                        emojis = None
                    if board is None:
                        continue
                    finished = self._components_finished(components)
                    if (
                        board != revealed
                        or unknown
                        or finished
                        or emojis != emoji_overrides
                    ):
                        break
                revealed, emoji_overrides = board, emojis

    @commands.command(name="simot")
    @commands.guild_only()
    async def simot(self, ctx: Context):
        """Generate a random ``$ot`` board for testing the solver."""

        layout = _ot_random_layout()
        view = SimOTView(ctx, layout)
        await ctx.send(
            OT_TEXT
            + "\nNumber of different colors: **6**"
            + "\nRun `fish ot` for recommendations.",
            view=view,
        )

    @commands.command(name="oc", aliases=("sphere",))
    @commands.guild_only()
    async def sphere(self, ctx: Context):
        """Show the best next move for a Mudae sphere chest game."""
        await self._run_sphere(ctx)

    @commands.hybrid_group(name="mudae")
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mudae(self, ctx: Context):
        """Use Mudae wish tracking, series tools, and sphere solvers."""
        await ctx.send(
            "Choose `oc`, `oq`, `ot`, `wish`, `wishseries`, `wishkakera`, `wishlist`, "
            "`wishserieslist`, `unwish`, `clearwish`, `unwishseries`, "
            "`clearwishseries`, `unwishkakera`, `wishserieska`, `scrapeseries`, "
            "`serieslist`, `wishbundle`, `recent-claimed`, `toggle`, or `copy`."
        )

    @mudae.command(
        name="ot",
        aliases=("spheret",),
        description="Show safe and dangerous moves for a Mudae OT sphere game.",
    )
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mudae_ot(self, ctx: Context):
        """Show safe and dangerous moves for a Mudae ``$ot`` game."""

        await self._run_sphere_ot(ctx)

    @mudae.command(
        name="oc",
        aliases=("sphere",),
        description="Show the best next move for a Mudae sphere chest game.",
    )
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mudae_oc(self, ctx: Context):
        """Show the best next move for a Mudae sphere chest game."""
        await self._run_sphere(ctx)

    async def _run_sphere(self, ctx: Context):
        """Show the best next move for a Mudae sphere chest game."""
        if not self.bot.user:
            raise commands.BadArgument("Bot not fully loaded, please wait.")
        target_ids = [self.bot.user.id, MudaeID]
        mudae_msg: Optional[discord.Message] = None

        async for msg in ctx.channel.history(limit=8):
            if msg.author.id not in target_ids or not msg.components:
                continue
            if msg.author.bot and OC_TEXT in msg.content:
                mudae_msg = msg
                break

        if not mudae_msg:
            raise commands.BadArgument(
                "No sphere chest found. Run `$oc` or `fish simsphere` first, then try again."
            )

        revealed, unknown = self._parse_sphere_message_tolerant(mudae_msg)
        if revealed is None:
            raise commands.BadArgument(
                "Could not parse the sphere chest grid from the message."
            )

        unknown_error = (
            str(UnsupportedSphereEmoji(next(iter(unknown.values()))))
            if unknown
            else None
        )
        await self._show_sphere(
            ctx,
            revealed,
            mudae_msg,
            unknown_positions=set(unknown),
            unknown_error=unknown_error,
        )

    async def _show_sphere(
        self,
        ctx: Context,
        revealed: dict[int, str],
        mudae_msg: discord.Message,
        *,
        unknown_positions: set[int] | None = None,
        unknown_error: str | None = None,
    ):

        recommendation = _best_next_click(revealed)
        has_unknown = bool(unknown_positions)
        view = SphereView(
            ctx,
            revealed,
            None if has_unknown else recommendation,
            unknown_positions=unknown_positions,
            disabled=has_unknown,
        )
        if unknown_error:
            view.message = await ctx.send(content=unknown_error, view=view)
        else:
            view.message = await ctx.send(view=view)
        if has_unknown:
            return

        while True:
            try:
                event = await self.bot.wait_for(
                    "raw_message_edit",
                    check=lambda e: e.message_id == mudae_msg.id,
                    timeout=120.0,
                )
            except asyncio.TimeoutError:
                break

            components = event.data.get("components", [])
            if not components:
                continue
            new_revealed, unknown = self._parse_sphere_components_tolerant(components)
            if unknown:
                if new_revealed is not None:
                    view.revealed = new_revealed
                view.unknown_positions = set(unknown)
                view.recommendation = None
                view.disabled = True
                view._build()
                error = str(UnsupportedSphereEmoji(next(iter(unknown.values()))))
                try:
                    await view.message.edit(content=error, view=view)
                except discord.HTTPException:
                    pass
                break
            if new_revealed is None or new_revealed == view.revealed:
                continue

            if len(new_revealed) >= 5:
                view.revealed = new_revealed
                view.recommendation = None
                view._build()
                try:
                    await view.message.edit(view=view)
                except discord.HTTPException:
                    pass
                break

            view.revealed = new_revealed
            view.recommendation = _best_next_click(new_revealed)
            view._build()
            try:
                await view.message.edit(view=view)
            except discord.HTTPException:
                break

    @commands.command(name="oq", aliases=("sphereq",))
    @commands.guild_only()
    async def sphereq(self, ctx: Context):
        """Show the best next moves for a Mudae OQ sphere game."""
        await self._run_sphereq(ctx)

    @mudae.command(
        name="oq",
        aliases=("sphereq",),
        description="Show the best next moves for a Mudae OQ sphere game.",
    )
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mudae_oq(self, ctx: Context):
        """Show the best next moves for a Mudae OQ sphere game."""
        await self._run_sphereq(ctx)

    async def _run_sphereq(self, ctx: Context):
        """Show the best next moves for a Mudae OQ sphere game."""
        if not self.bot.user:
            raise commands.BadArgument("Bot not fully loaded, please wait.")

        target_ids = [self.bot.user.id, MudaeID]
        mudae_msg: Optional[discord.Message] = None
        async for message in ctx.channel.history(limit=8):
            if message.author.id not in target_ids or not message.components:
                continue
            if message.author.bot and OQ_TEXT in message.content:
                mudae_msg = message
                break

        if not mudae_msg:
            raise commands.BadArgument(
                "No OQ sphere game found. Run `$oq` first, then try again."
            )

        revealed, unknown = self._parse_oq_message_tolerant(mudae_msg)
        if revealed is None:
            raise commands.BadArgument("Could not parse the OQ sphere grid.")

        await self._show_board(ctx, mudae_msg, revealed, unknown)

    @commands.command(name="simoc")
    async def simoc(self, ctx: Context):
        """Generate a random sphere chest for testing"""
        import random

        candidates = [i for i in range(GRID_SIZE * GRID_SIZE) if i != CENTER]
        red_pos = random.choice(candidates)
        layout: dict[int, str] = {red_pos: "red"}

        orange_candidates = [
            i
            for i in range(GRID_SIZE * GRID_SIZE)
            if i not in layout and _adjacent(i, red_pos)
        ]
        for pos in random.sample(orange_candidates, min(2, len(orange_candidates))):
            layout[pos] = "orange"

        yellow_candidates = [
            i
            for i in range(GRID_SIZE * GRID_SIZE)
            if i not in layout and _same_diag(i, red_pos) and not _adjacent(i, red_pos)
        ]
        for pos in random.sample(yellow_candidates, min(3, len(yellow_candidates))):
            layout[pos] = "yellow"

        green_candidates = [
            i
            for i in range(GRID_SIZE * GRID_SIZE)
            if i not in layout
            and (_same_row(i, red_pos) or _same_col(i, red_pos))
            and not _same_diag(i, red_pos)
        ]
        for pos in random.sample(green_candidates, min(4, len(green_candidates))):
            layout[pos] = "green"

        for i in range(GRID_SIZE * GRID_SIZE):
            if i not in layout:
                if (
                    _same_row(i, red_pos)
                    or _same_col(i, red_pos)
                    or _same_diag(i, red_pos)
                ):
                    layout[i] = "teal"
                else:
                    layout[i] = "blue"

        view = SimSphereView(ctx, layout)
        await ctx.send(OC_TEXT + "\nRun `fish sphere` for help.", view=view)


class SimSphereView(discord.ui.View):
    def __init__(self, ctx: Context, layout: dict[int, str]):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.layout = layout
        self.revealed: dict[int, str] = {}
        self.clicks = 0
        self._emoji_map = {
            "red": sp,
            "orange": spO,
            "yellow": spY,
            "green": spG,
            "teal": spT,
            "blue": spB,
        }
        self._hidden = spU
        self._build()

    def _build(self) -> None:
        self.clear_items()
        for idx in range(GRID_SIZE * GRID_SIZE):
            row = idx // GRID_SIZE
            if idx in self.revealed:
                color = self.revealed[idx]
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.primary,
                    emoji=self._emoji_map[color],
                    disabled=True,
                    row=row,
                )
            else:
                btn = discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    emoji=self._hidden,
                    disabled=self.clicks >= 5,
                    row=row,
                )
                btn.callback = self._make_callback(idx)
            self.add_item(btn)

    def _make_callback(self, idx: int):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.ctx.author.id:
                await interaction.response.defer()
                return
            self.revealed[idx] = self.layout[idx]
            self.clicks += 1
            self._build()
            await interaction.response.edit_message(view=self)

        return callback


class SimOTView(discord.ui.View):
    """Interactive local OT board used by the text-only ``simot`` command."""

    def __init__(self, ctx: Context, layout: dict[int, str]):
        super().__init__(timeout=120)
        self.ctx = ctx
        self.layout = layout
        self.revealed: dict[int, str] = {}
        self.blue_clicks = 0
        self._build()

    def _build(self) -> None:
        self.clear_items()
        for position in range(GRID_SIZE * GRID_SIZE):
            row = position // GRID_SIZE
            if position in self.revealed:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.primary,
                    emoji=SphereOTView._emoji_for_colour(self.revealed[position]),
                    disabled=True,
                    row=row,
                )
            else:
                button = discord.ui.Button(
                    style=discord.ButtonStyle.secondary,
                    emoji=spU,
                    disabled=self.blue_clicks >= 4,
                    row=row,
                )
                button.callback = self._make_callback(position)
            self.add_item(button)

    def _make_callback(self, position: int):
        async def callback(interaction: discord.Interaction) -> None:
            if interaction.user.id != self.ctx.author.id:
                await interaction.response.defer()
                return
            colour = self.layout[position]
            self.revealed[position] = colour
            if colour == "blue":
                self.blue_clicks += 1
            self._build()
            await interaction.response.edit_message(view=self)

        return callback
