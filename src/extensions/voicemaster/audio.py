"""Streaming stereo effects. Only Discord's audio thread owns the DSP state."""

from __future__ import annotations

import ctypes as c
import math
import weakref
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Literal, get_args

import audioop
import discord
import numpy as np
from discord.ext import commands

Effect = Literal["none", "echo", "bass", "radio", "tremolo"]
EFFECTS = get_args(Effect)
LIMITS = {"volume": (0, 150), "pitch": (-12, 12), "speed": (0.5, 2), "tone": (-10, 10)}
RATE = 48000
SAMPLES = 960  # Discord requests 20 ms of signed 16-bit stereo PCM.


@dataclass(frozen=True, slots=True)
class Mix:
    volume: float = 100
    pitch: float = 0
    speed: float = 1
    tone: float = 0
    effect: Effect = "none"

    def change(self, **values: Any) -> Mix:
        for key, raw in values.items():
            if key == "effect":
                effect = str(raw).lower()
                if effect not in EFFECTS:
                    raise commands.BadArgument(
                        "Choose an effect: " + ", ".join(EFFECTS) + "."
                    )
                values[key] = effect
            elif key in LIMITS:
                low, high = LIMITS[key]
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    value = math.nan
                if not low <= value <= high:
                    raise commands.BadArgument(
                        f"{key.title()} must be between {low} and {high}."
                    )
                values[key] = value
            else:
                raise commands.BadArgument("Use volume, pitch, speed, tone or effect.")
        result = replace(self, **values)
        if (result.pitch or result.speed != 1) and not _lib:
            raise commands.BadArgument("Pitch and speed are unavailable on this host.")
        return result

    def summary(self) -> str:
        return (
            f"Volume **{self.volume:g}%** · Pitch **{self.pitch:+g} st** · Speed **{self.speed:g}×**\n"
            f"Tone **{self.tone:+g}** · Effect **{self.effect.title()}**"
        )


def _load_library() -> c.CDLL | None:
    """Bind the Rubber Band streaming C API; normal playback needs no stretcher."""
    try:
        lib = c.CDLL("librubberband.so.2")
        state, planes = c.c_void_p, c.POINTER(c.POINTER(c.c_float))
        for name, result, *args in (
            ("new", state, c.c_uint, c.c_uint, c.c_int, c.c_double, c.c_double),
            ("delete", None, state),
            ("set_time_ratio", None, state, c.c_double),
            ("set_pitch_scale", None, state, c.c_double),
            ("set_max_process_size", None, state, c.c_uint),
            ("get_preferred_start_pad", c.c_uint, state),
            ("get_start_delay", c.c_uint, state),
            ("available", c.c_int, state),
            ("process", None, state, planes, c.c_uint, c.c_int),
            ("retrieve", c.c_uint, state, planes, c.c_uint),
        ):
            function = getattr(lib, "rubberband_" + name)
            function.restype = result
            function.argtypes = args
        return lib
    except (OSError, AttributeError):
        return None


_lib = _load_library()


class _Stretch:
    def __init__(self, mix: Mix):
        assert _lib is not None
        self.lib = _lib
        # RealTime | ThreadingNever | PitchHighConsistency | ChannelsTogether
        self.state = self.lib.rubberband_new(
            RATE, 2, 0x14010001, 1 / mix.speed, 2 ** (mix.pitch / 12)
        )
        if not self.state:
            raise RuntimeError("Could not start the live audio processor.")
        weakref.finalize(self, self.lib.rubberband_delete, self.state)
        self.lib.rubberband_set_max_process_size(self.state, SAMPLES)
        self.mix = mix
        self.tail_frames = 0
        self.remaining = 0.0
        self.buffer = np.zeros((2, SAMPLES), dtype=np.float32)
        pointer = c.POINTER(c.c_float)
        self.planes = (pointer * 2)(
            *(row.ctypes.data_as(pointer) for row in self.buffer)
        )
        self.skip = self.lib.rubberband_get_start_delay(self.state)
        pad = self.lib.rubberband_get_preferred_start_pad(self.state)
        while pad:
            size = min(pad, SAMPLES)
            self.lib.rubberband_process(self.state, self.planes, size, 0)
            pad -= size

    def read(self, source: discord.AudioSource, mix: Mix) -> bytes:
        if self.mix.speed != mix.speed:
            self.lib.rubberband_set_time_ratio(self.state, 1 / mix.speed)
        if self.mix.pitch != mix.pitch:
            self.lib.rubberband_set_pitch_scale(self.state, 2 ** (mix.pitch / 12))
        self.mix = mix
        while self.tail_frames < 6 and (
            (not self.tail_frames and self.remaining < SAMPLES)
            or self.lib.rubberband_available(self.state) < self.skip + SAMPLES
        ):
            raw = b"" if self.tail_frames else source.read()
            count = len(raw) // 4
            if count:
                self.remaining += count / mix.speed
                stereo = np.frombuffer(raw, dtype="<i2").reshape(-1, 2)
                np.multiply(stereo.T, 1 / 32768, out=self.buffer[:, :count])
                self.lib.rubberband_process(self.state, self.planes, count, 0)
            else:
                # Feed silence only as needed to drain latency, rather than
                # processing the entire tail in a single 20 ms audio callback.
                if self.remaining < 0.5:
                    return b""
                self.buffer.fill(0)
                self.tail_frames += 1
                self.lib.rubberband_process(
                    self.state, self.planes, SAMPLES, int(self.tail_frames == 6)
                )
        available = self.lib.rubberband_available(self.state)
        if available <= self.skip or self.remaining < 0.5:
            return b""
        available -= self.skip
        while self.skip:
            dropped = self.lib.rubberband_retrieve(
                self.state, self.planes, min(self.skip, SAMPLES)
            )
            if not dropped:
                return b""
            self.skip -= dropped
        count = self.lib.rubberband_retrieve(
            self.state, self.planes, min(available, SAMPLES, round(self.remaining))
        )
        if not count:
            return b""
        self.remaining -= count
        self.buffer[:, count:] = 0
        self.buffer *= 32768
        return self.buffer.T.clip(-32768, 32767).astype("<i2").tobytes()


class LiveAudio(discord.AudioSource):
    """Keep effect memory per song, and the settings across songs."""

    def __init__(self, source: discord.AudioSource, mix: Mix):
        self.source = source
        self.mix = mix
        self.stretch: _Stretch | None = None
        self.low = self.filter = None
        self.effect = "none"
        self.delay: deque[bytes] = deque(maxlen=13)
        self.phase = 0

    def cleanup(self) -> None:
        self.source.cleanup()

    def read(self) -> bytes:
        mix = self.mix
        if self.stretch is None and (mix.pitch or mix.speed != 1):
            self.stretch = _Stretch(mix)
        # Keep draining the same stream on reset: dropping it skips buffered audio.
        data = (
            self.stretch.read(self.source, mix) if self.stretch else self.source.read()
        )
        if not data:
            return b""
        if mix.tone:
            low, self.low = audioop.ratecv(data, 2, 2, RATE, RATE, self.low, 1, 7)
            weight = abs(mix.tone) / 10
            dry = 1 - weight * (0.8 if mix.tone < 0 else 0.1)
            wet = weight * (0.8 if mix.tone < 0 else -0.75)
            data = audioop.add(audioop.mul(data, 2, dry), audioop.mul(low, 2, wet), 2)
        else:
            self.low = None
        if self.effect != mix.effect:
            self.effect = mix.effect
            self.delay.clear()
            self.filter = None
            self.phase = 0
        if self.effect == "echo":
            if len(self.delay) == self.delay.maxlen:
                data = audioop.add(data, audioop.mul(self.delay[0], 2, 0.35), 2)
            self.delay.append(data)
        elif self.effect == "bass":
            bass, self.filter = audioop.ratecv(
                data, 2, 2, RATE, RATE, self.filter, 1, 50
            )
            data = audioop.add(audioop.mul(data, 2, 0.85), bass, 2)
        elif self.effect == "radio":
            mono = audioop.tomono(data, 2, 0.5, 0.5)
            low, self.filter = audioop.ratecv(
                mono, 2, 1, RATE, RATE, self.filter, 1, 12
            )
            mid = audioop.add(mono, audioop.mul(low, 2, -1), 2)
            data = audioop.tostereo(audioop.mul(mid, 2, 1.5), 2, 1, 1)
        elif self.effect == "tremolo":
            data = audioop.mul(
                data, 2, 0.65 + 0.35 * math.cos(self.phase * math.tau / 12)
            )
            self.phase = (self.phase + 1) % 12
        return data
