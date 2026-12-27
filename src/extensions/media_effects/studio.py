"""Shared definitions and bounded rendering for local filters and templates."""

from __future__ import annotations

import math
import random
import re
import tempfile
from pathlib import Path
from typing import Any

import cv2
from PIL import Image, ImageOps

from . import art, editing, motion, templates, visual, wordcloud
from . import processing as fx
from .runtime import cancellable_to_thread

MODULES = (art, motion, templates, visual)
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    name: (description, defaults.copy())
    for module in MODULES
    for name, (description, defaults) in module.SPECS.items()
}
SPECS.update(
    {
        "wordcloud": (
            "Make a word cloud from your saved messages.",
            {
                "days": 30,
                "limit": 60,
                "seed": 1,
                "user": "",
                "channel": "",
                "global": False,
            },
        ),
        "asciiimage": ("Export a picture as copyable ASCII text.", {"size": 48}),
        "recaption": ("Replace an existing caption.", {"text": "Fishie"}),
    }
)
RANGES: dict[str, dict[str, tuple[float, float]]] = {
    name: r for module in MODULES for name, r in module.RANGES.items()
}
RANGES.update(
    {
        "wordcloud": {"limit": (5, 100), "days": (1, 365), "seed": (0, 65535)},
        "asciiimage": {"size": (8, 100)},
    }
)
CHOICES: dict[str, dict[str, tuple[str, ...]]] = {
    name: c for module in MODULES for name, c in module.CHOICES.items()
}
ANIMATED = {name for module in MODULES for name in module.ANIMATED}
GENERATORS = {*templates.GENERATORS, "wordcloud"}
OVERLAYS = tuple(sorted(set(templates.SPECS) - GENERATORS))
SECOND = {"wrap", "rtx"}
for name in SECOND:
    SPECS[name][1]["second"] = ""
RAMP = {"implode", "explode", "oilpaint", "pixelate", "blur", "charcoal"}
LEGACY = RAMP - {"charcoal"}
for name in LEGACY:
    SPECS[name] = (
        f"Animate {name}.",
        {
            "pixelate": {"size": 24},
            "blur": {"radius": 12.0, "blur_type": "gaussian"},
            "implode": {"strength": 0.65},
            "explode": {"strength": 0.65},
        }.get(name, {}),
    )
    RANGES[name] = {
        "pixelate": {"size": (2, 96)},
        "blur": {"radius": (1, 32)},
        "implode": {"strength": (0.1, 1)},
        "explode": {"strength": (0.1, 1)},
    }.get(name, {})
for name in RAMP:
    SPECS[name][1].update(animate=False, reverse=False, loop=False)
POSITIONAL = {
    "blur": "radius",
    "implode": "strength",
    "explode": "strength",
    "pixelate": "size",
    "ascii": "size",
    **{name: "text" for name, (_, d) in SPECS.items() if "text" in d},
    "chromakey": "color",
    "opacity": "opacity",
    "gradientmap": "colors",
    "lut": "preset",
    "swaprgba": "order",
    "tiledice": "grid",
    "scramble": "grid",
    "wordcloud": "user",
    "invertrgba": "channels",
    "invertlab": "channels",
    "croppolygon": "sides",
    "multiply": "grid",
    "layer": "grid",
    "asciiimage": "size",
    "emojimosaic": "size",
    "motionblur": "radius",
    "zoomblur": "radius",
    "radialblur": "radius",
    "slide": "direction",
}
COORDS = {
    "offset": ("x", "y"),
    "stretch": ("width", "height"),
    "skew": ("x", "y"),
    "rotate3d": ("pan", "tilt", "roll"),
}
ALIASES = {
    "colorremove": "chromakey",
    "colourremove": "chromakey",
    "mandala": "mandalascope",
    "kaleidoscope": "mandalascope",
    "patpat": "pat",
    "headpat": "pat",
    "vegastimecode": "timecode",
    "vegaswave": "waves",
    "edge": "edgedetect",
    "polaroid": "instantcamera",
    "cropnft": "crophexagon",
    "wall": "multiply",
    "ytframe": "youtube",
    "rendertext": "textrender",
    "speechballoon": "speechbubble",
    "solarise": "solarize",
    "colourgrade": "huegrade",
    "ascii-image": "asciiimage",
}
# Preserve existing text names like youtube (search), dice and pet.
DIRECT = {"youtube": "ytframe"}
QUALIFIED = {
    ("color", "remove"): "chromakey",
    ("colour", "remove"): "chromakey",
    ("ascii", "image"): "asciiimage",
    ("text", "render"): "textrender",
    ("contrast", "multiply"): "contrastmultiply",
    ("crop", "nft"): "crophexagon",
    **{("crop", k): "crop" + k for k in ("hexagon", "rounded", "polygon")},
    **{("overlay", k): k for k in OVERLAYS},
    **{
        ("text", k): k
        for k in (
            "news",
            "notification",
            "subtitle",
            "snapchat",
            "demotivate",
            "tiktok",
            "youtube",
        )
    },
}

RANDOM_VISUAL = tuple(
    sorted(SPECS.keys() - GENERATORS - {"asciiimage", "flash", "recaption"})
)


def generator(effect: str, opts: dict[str, Any]) -> bool:
    return effect in GENERATORS or (
        effect == "random" and opts.get("category") == "generator"
    )


def ramp_requested(argument: str) -> bool:
    return bool(
        re.search(
            r"(?:^|\s)--?(?:gif|animate|animated|loop|reverse|fullrandom|fr)(?:\s|$)",
            argument,
            re.I,
        )
    )


_VARIANTS = {
    "resize": ("stretch", {"width", "height"}),
    "rotate": ("rotate3d", {"pan", "tilt", "roll"}),
    "squishy": ("dance", {"bpm"}),
    "wave": ("waves", {"amplitude", "length", "direction", "still"}),
    "quilt": ("multiply", {"mirror", "rotate"}),
    "huerotate": ("huegrade", {"space", "gain", "gamma", "saturation", "offset"}),
    "invert": ("invertrgba", {"channels"}),
}


def variant(effect: str, argument: str) -> tuple[str, str]:
    flags = set(re.findall(r"(?:^|\s)--?([\w-]+)", argument.casefold()))
    if effect in _VARIANTS:
        target, keys = _VARIANTS[effect]
        if flags & keys:
            return target, argument
    elif effect == "blur":
        match = re.search(
            r"(?:^|\s)--?(?:type|blur_type)(?:\s+|=)(radial|zoom|motion)\b",
            argument,
            re.I,
        )
        if (
            match
            and not flags & {"position", "shape", "size"}
            and not ramp_requested(argument)
        ):
            return match[1].lower() + "blur", argument[: match.start()] + argument[
                match.end() :
            ]
        if "angle" in flags or "vertical" in flags:
            return "motionblur", argument
    elif effect == "zoom":
        for name in ("inout", "outin"):
            if name in flags:
                return name, re.sub(rf"(?i)(?:^|\s)--?{name}\b", "", argument)
    return effect, argument


def settings(effect: str, provided: dict[str, Any]) -> dict[str, Any]:
    """Apply bounds and only randomize omitted options. Never invent inputs."""
    defaults = SPECS[effect][1]
    result = {**defaults, **provided}
    full = provided.get("fullrandom") and not provided.get("norandom")
    rng = random.SystemRandom()

    def color() -> str:
        return f"#{rng.randrange(1 << 24):06x}"

    for key, default in defaults.items():
        # Randomize the image, never which messages it is allowed to use.
        pick = (
            full
            and key not in provided
            and not (
                effect == "wordcloud" and key in {"global", "channel", "user", "days"}
            )
        )
        choices = CHOICES.get(effect, {}).get(key)
        limits = RANGES.get(effect, {}).get(key)
        if choices:
            if pick:
                result[key] = rng.choice(choices)
            if str(result[key]).casefold() not in {str(c).casefold() for c in choices}:
                raise ValueError(f"Choose {key} from: {', '.join(choices[:12])}.")
            if key != "font":
                result[key] = str(result[key]).casefold()
        elif limits:
            lo, hi = limits
            if pick:
                result[key] = (
                    rng.randint(int(lo), int(hi))
                    if isinstance(default, int)
                    else round(rng.uniform(lo, hi), 2)
                )
            else:
                try:
                    value = float(result[key])
                except (TypeError, ValueError):
                    raise ValueError(f"Use a number for {key}.") from None
                if not math.isfinite(value) or not lo <= value <= hi:
                    raise ValueError(f"Choose {key} between {lo} and {hi}.")
                result[key] = round(value) if isinstance(default, int) else value
        elif pick:
            if isinstance(default, bool):
                result[key] = bool(rng.getrandbits(1))
            elif key in ("color", "outline") and isinstance(default, str):
                result[key] = color()
            elif key == "colors":
                result[key] = " ".join(color() for _ in range(3))
            elif key == "order":
                result[key] = "".join(rng.sample("rgb", 3)) + "a"
            elif key == "channels":
                result[key] = rng.choice(
                    tuple("lab" if effect == "invertlab" else "rgb")
                )
            elif key == "text":
                result[key] = rng.choice(
                    ("Gone fishing", "Fishie", "One more game", "brb", "Hello!")
                )
            elif key == "background":
                result[key] = rng.choice((default, color()))
        if isinstance(default, str) and len(str(result[key])) > 500:
            raise ValueError(f"Use at most 500 characters for {key}.")
    if effect == "pixelsort" and result["lower"] >= result["upper"]:
        if not full:
            raise ValueError("Lower must be below upper.")
        if "upper" not in provided:
            result["upper"] = 255
        if "lower" not in provided:
            result["lower"] = 0
    if effect in RAMP and (full or result["reverse"] or result["loop"]):
        result["animate"] = True
    if effect == "ascii" and result.get("mono"):
        result["color"] = False
    return result


def _render(
    effect: str,
    frame: Image.Image,
    options: dict[str, Any],
    progress: float,
    second: Image.Image | None,
) -> Image.Image:
    strength = 1.0
    if effect in RAMP and options["animate"]:
        strength = (
            1 - abs(2 * progress - 1) if options["loop"] else min(1.0, progress * 1.05)
        )
        if options["reverse"]:
            strength = 1 - strength
        if strength < 0.001:
            return frame
    if effect in LEGACY:
        args = options.copy()
        for key in ("radius", "strength", "size"):
            if key in args:
                value = args[key] * strength
                args[key] = (
                    max(2, round(value))
                    if key == "size"
                    else max(0.1 if key == "radius" else 0, value)
                )
        output = fx.STATIC_EFFECTS[effect](frame, args)
        return Image.blend(frame, output, strength) if effect == "oilpaint" else output
    if effect == "charcoal":
        options = {**options, "amount": options["amount"] * strength}
    for module in MODULES:
        if effect in module.SPECS:
            return module.render(effect, frame, options, progress, second)
    raise ValueError("Unknown image effect.")


def _encode_clip(
    frames: list[Image.Image], source: Path, android: bool
) -> fx.EffectResult:
    output = source.with_name("effect.mp4")
    w, h = frames[0].size
    fx._run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgba",
            "-s",
            f"{w}x{h}",
            "-r",
            "12",
            "-i",
            "pipe:0",
            "-i",
            str(source),
            "-map",
            "0:v",
            "-map",
            "1:a?",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-preset",
            "veryfast",
            "-crf",
            "38" if android else "19",
            "-c:a",
            "aac",
            *(
                [
                    "-af",
                    editing.ANDROID_AUDIO,
                    "-ar",
                    "16000",
                    "-ac",
                    "1",
                    "-b:a",
                    "24k",
                ]
                if android
                else []
            ),
            "-movflags",
            "+faststart",
            str(output),
        ],
        input_data=b"".join(im.tobytes() for im in frames),
    )
    return fx.EffectResult(output.read_bytes(), output.name)


@cancellable_to_thread
def apply(
    data: bytes, effect: str, options: dict[str, Any], second_data: bytes | None = None
) -> fx.EffectResult:
    if effect in GENERATORS:
        if effect == "wordcloud":
            output = wordcloud.draw(
                options["_counts"], options["limit"], options["seed"]
            )
        else:
            output = templates.render(
                effect, Image.new("RGBA", (1, 1)), options, 0, None
            )
        return fx._save_frames([output], [100], filename=effect)
    with tempfile.TemporaryDirectory(prefix="fishie-studio-") as directory:
        video = None
        try:
            frames, delays, _ = fx._load_image_frames(data, preserve_transparency=True)
        except fx.NotPillowMedia:
            video = Path(directory) / "input.media"
            video.write_bytes(data)
            frames, delays = editing._video_frames(video, fx._probe_path(str(video)))
        if effect == "asciiimage":
            return fx.EffectResult(
                art.as_text(frames[0], options["size"]).encode(),
                "ascii.txt",
                displayable=False,
            )
        second = None
        if second_data:
            try:
                second = editing._first(second_data)
            except OSError as error:
                raise ValueError("Use an image for the second input.") from error
        elif effect == "wrap":
            second = ImageOps.mirror(frames[0])
        if (
            len(frames) == 1
            and (effect in ANIMATED or options.get("animate"))
            and not options.get("still")
        ):
            base = frames[0]
            base.thumbnail((512, 512), Image.Resampling.LANCZOS)
            count, delay = 24, 80
            if effect == "dance":
                count = round(4 * 60 / 0.05 / options["bpm"])
                delay = 50
            elif effect in ("sidetoside", "uptodown"):
                count, delay = 2, 300
            frames, delays = [base] * count, [delay] * count
        total = sum(delays)
        start, stop = fx._visual_effect_window(
            options, total / 1000 if len(frames) > 1 else 0
        )
        end = total if stop is None else stop * 1000
        start_ms = 1000 * start
        elapsed = 0
        # Bound both working buffers and cumulative output (templates can enlarge inputs).
        max_edge = min(2048, math.isqrt(40_000_000 // len(frames)))
        target = None
        for i, frame in enumerate(frames):
            if max(frame.size) > max_edge:
                frame = ImageOps.contain(
                    frame, (max_edge, max_edge), Image.Resampling.LANCZOS
                )
            apply_now = len(frames) == 1 or start_ms <= elapsed < end
            options["_seconds"] = elapsed / 1000
            phase = max(0, elapsed - start_ms) / max(1, end - start_ms)
            elapsed += delays[i]
            try:
                output = (
                    _render(effect, frame, options, phase, second)
                    if apply_now
                    else frame
                )
                if output.mode != "RGBA":
                    output = output.convert("RGBA")
            except cv2.error as error:
                raise ValueError(
                    "Try a larger image or a smaller effect radius."
                ) from error
            if target is None:
                if max(output.size) > max_edge:
                    output.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
                target = output.size
            if output.size != target:
                output = ImageOps.pad(output, target, Image.Resampling.LANCZOS)
            frames[i] = output
        if video and effect not in {
            "chromakey",
            "opacity",
            "speechbubble",
            "crophexagon",
            "croppolygon",
            "croprounded",
            "invertrgba",
        }:
            return _encode_clip(frames, video, effect == "android")
        return fx._save_frames(frames, delays, filename=effect)
