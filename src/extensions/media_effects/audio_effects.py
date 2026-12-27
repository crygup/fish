from __future__ import annotations

import random
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from utils.paths import FILES_ROOT

from .asset_catalog import catalog_entries

AUDIO_EFFECTS_ROOT = FILES_ROOT / "audio" / "effects"
AUDIO_EFFECTS_CATALOG = AUDIO_EFFECTS_ROOT / "catalog.json"
MAX_SOUND_COUNT = 24


@dataclass(frozen=True, slots=True)
class AudioEffect:
    id: int
    name: str
    display_name: str
    category: str
    path: Path
    duration: float

    @property
    def label(self) -> str:
        return f"{self.id}. {self.display_name} ({self.category.title()})"


def _normalized_lookup(value: object) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value).casefold())


@lru_cache(maxsize=1)
def audio_effect_catalog() -> tuple[AudioEffect, ...]:
    catalog: list[AudioEffect] = []
    for entry, path in catalog_entries(
        AUDIO_EFFECTS_CATALOG,
        AUDIO_EFFECTS_ROOT,
        "effects",
        "audio-effect",
        frozenset({".mp3"}),
    ):
        try:
            catalog.append(
                AudioEffect(
                    id=int(entry["id"]),
                    name=str(entry["name"]),
                    display_name=str(entry["display_name"]),
                    category=str(entry["category"]),
                    path=path,
                    duration=float(entry["duration"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    if not catalog:
        raise RuntimeError("No bundled audio effects are available.")
    return tuple(sorted(catalog, key=lambda effect: effect.id))


def find_audio_effect(value: str, *, allow_random: bool = True) -> AudioEffect:
    catalog = audio_effect_catalog()
    normalized = _normalized_lookup(value)
    if allow_random and normalized in {"", "random", "rand"}:
        return random.choice(catalog)
    if normalized.isdecimal():
        requested_id = int(normalized)
        for effect in catalog:
            if effect.id == requested_id:
                return effect
    exact = [
        effect
        for effect in catalog
        if normalized
        in {
            _normalized_lookup(effect.name),
            _normalized_lookup(effect.display_name),
            _normalized_lookup(f"{effect.category}_{effect.name}"),
        }
    ]
    if exact:
        return exact[0]
    partial = [
        effect
        for effect in catalog
        if normalized and normalized in _normalized_lookup(effect.name)
    ]
    if len(partial) == 1:
        return partial[0]
    raise ValueError("Unknown sound effect. Use its catalog ID, name, or `random`.")


@lru_cache(maxsize=32)
def audio_effect_data(effect_id: int) -> bytes:
    """Read a bundled effect through a small bounded in-memory cache."""

    effect = find_audio_effect(str(effect_id), allow_random=False)
    return effect.path.read_bytes()


def parse_sound_count(value: str) -> str:
    value = value.casefold()
    if value in {"few", "several", "many"}:
        return value
    if re.fullmatch(r"[1-9][0-9]?", value) and int(value) <= MAX_SOUND_COUNT:
        return value
    raise ValueError(f"Choose 1–{MAX_SOUND_COUNT} sounds, few, several or many.")


def sound_sequence(
    selector: str, count: str, seconds: float, options: dict[str, Any]
) -> list[tuple[bytes, float, dict[str, Any]]]:
    """Space short accents across a clip without stacking sounds over each other."""
    start = float(options["at"])
    remaining = seconds - start
    count = parse_sound_count(count)
    if count == "few":
        total = 2 if remaining < 6 else 3
    elif count == "several":
        total = min(6, max(3, round(remaining / 2.5)))
    elif count == "many":
        total = min(12, max(4, round(remaining / 1.2)))
    else:
        total = int(count)
    if options["loop"]:
        raise ValueError("Use either a sound count or a loop, not both.")
    if remaining < total * 0.15:
        raise ValueError("There isn't enough time for that many sounds.")
    slot = remaining / total
    speed = float(options["speed"])
    trim = float(options["source_start"])
    stop = float(options["source_stop"])
    length = min(float(options["duration"]) or seconds * speed, slot * 0.9 * speed)
    if stop:
        if stop <= trim:
            raise ValueError("Audio source stop must be after its start time.")
        length = min(length, stop - trim)

    if selector.casefold() in {"", "rand", "random"}:
        # Prefer complete, short sounds over fragments of long voice lines.
        pool = [s for s in audio_effect_catalog() if s.duration > trim]
        if len(pool) < total:
            raise ValueError("Not enough different sounds fit that start time.")
        random.shuffle(pool)
        pool.sort(key=lambda s: max(0, s.duration - trim - min(length, 2.5)))
        picks = pool[:total]
        random.shuffle(picks)
    else:
        sound = find_audio_effect(selector)
        if sound.duration <= trim:
            raise ValueError("The start time is past the end of that sound.")
        picks = [sound] * total

    entries = []
    for i, sound in enumerate(picks):
        duration = min(length, sound.duration - trim)
        offset = 0.0
        if options["random_time"] and (not start or i > 0):
            offset = random.uniform(0, min(slot * 0.4, slot - duration / speed))
        params = dict(
            options,
            random_time=False,
            at=start + slot * i + offset,
            duration=duration,
            fade_out=options["fade_out"] or 0.06,
        )
        entries.append((audio_effect_data(sound.id), sound.duration, params))
    return entries
