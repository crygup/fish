"""Bounded GIF transformations and generated animations."""

from __future__ import annotations

import math
import random
import re
import zipfile
from io import BytesIO
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageOps

from utils.rich_text import text_font, wrap_inline_text

from .processing import EffectResult, _effect_color, _save_frames


def set_loop(data: bytes, plays: int) -> EffectResult:
    """Change only the loop extension. GIF repeat count excludes the first play."""
    if not 0 <= plays <= 65536:
        raise ValueError("Use 0 for forever, or between 1 and 65536 plays.")
    if not data.startswith((b"GIF87a", b"GIF89a")):
        raise ValueError("Provide an animated GIF.")
    with Image.open(BytesIO(data)) as image:
        if not getattr(image, "is_animated", False):
            raise ValueError("Provide an animated GIF.")
        if getattr(image, "n_frames", 1) > 300:
            raise ValueError("Animated images are limited to 300 frames.")
    # Skip the global color table; never search compressed pixel data.
    packed = data[10]
    pos = 13 + (3 * (2 << (packed & 7)) if packed & 128 else 0)
    prefix = b"\x21\xff\x0bNETSCAPE2.0\x03\x01"
    extension = (
        b""
        if plays == 1
        else prefix + max(0, plays - 1).to_bytes(2, "little") + b"\x00"
    )
    parts = [b"GIF89a", data[6:pos], extension]
    while pos < len(data) and data[pos] == 33:
        start = pos
        pos += 2
        while pos < len(data) and data[pos]:
            pos += 1 + data[pos]
        pos += 1
        if data[start + 3 : start + 14] not in {b"NETSCAPE2.0", b"ANIMEXTS1.0"}:
            parts.append(data[start:pos])
    return EffectResult(b"".join(parts) + data[pos:], "loop.gif")


def export_frames(frames: list[Image.Image]) -> EffectResult:
    if len(frames) < 2:
        raise ValueError("Provide an animation or a video.")
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for i, frame in enumerate(frames):
            with archive.open(f"frame-{i + 1:04}.png", "w") as output:
                frame.save(output, "PNG", compress_level=2)
            if buffer.tell() > 50 * 1024**2:
                raise ValueError(
                    "These frames exceed 50 MB. Use a shorter or smaller clip."
                )
    return EffectResult(buffer.getvalue(), "frames.zip", False)


def _morph(a: Image.Image, b: Image.Image) -> list[Image.Image]:
    # The images are constant. Estimate forward/backward motion once per pair.
    x, y = np.meshgrid(
        np.arange(a.width, dtype=np.float32), np.arange(a.height, dtype=np.float32)
    )

    def motion(src: Image.Image, dst: Image.Image) -> np.ndarray:
        flow = np.empty((src.height, src.width, 2), dtype=np.float32)
        return cv2.calcOpticalFlowFarneback(
            np.asarray(src.convert("L")),
            np.asarray(dst.convert("L")),
            flow,
            0.5,
            3,
            23,
            3,
            5,
            1.2,
            0,
        )

    def warp(src: Image.Image, flow: np.ndarray, fraction: float) -> Image.Image:
        return Image.fromarray(
            cv2.remap(
                np.asarray(src),
                x - flow[:, :, 0] * fraction,
                y - flow[:, :, 1] * fraction,
                cv2.INTER_LINEAR,
                borderMode=cv2.BORDER_REFLECT,
            )
        )

    forward, back = motion(a, b), motion(b, a)
    return [
        Image.blend(warp(a, forward, t), warp(b, back, 1 - t), t)
        for t in (i / 16 for i in range(1, 16))
    ]


def _canvas_size(value: str) -> tuple[int, int]:
    if not re.fullmatch(r"\d{2,3}x\d{2,3}", value.lower()):
        raise ValueError("Use a canvas size like 480x270.")
    width, height = map(int, value.lower().split("x"))
    if min(width, height) < 32 or max(width, height) > 640:
        raise ValueError("Canvas dimensions must be 32–640 pixels.")
    return width, height


def _background(
    size: tuple[int, int], image: Image.Image | None, color: str
) -> Image.Image:
    if color.casefold() in {"transparent", "none", "off"}:
        return Image.new("RGBA", size)
    if not color and image is not None:
        return ImageOps.fit(image, size, Image.Resampling.LANCZOS)
    return Image.new("RGBA", size, _effect_color(color or "black"))


def _typewriter(base: Image.Image | None, options: dict[str, Any]) -> list[Image.Image]:
    text = options.get("text", "").replace("\\n", "\n").strip()
    if not 1 <= len(text) <= 120:
        raise ValueError("Provide 1–120 characters after typewriter.")
    position = options.get("position", "center").lower().replace("_", "-")
    vertical = (
        "top" if options.get("top") else "bottom" if options.get("bottom") else ""
    )
    horizontal = (
        "left" if options.get("left") else "right" if options.get("right") else ""
    )
    if vertical or horizontal:
        position = "-".join(filter(None, (vertical, horizontal)))
    if position not in {
        "top-left",
        "top",
        "top-right",
        "left",
        "center",
        "right",
        "bottom-left",
        "bottom",
        "bottom-right",
    }:
        raise ValueError(
            "Use center, top, bottom, left, right or a corner like top-left."
        )

    color = _effect_color(options.get("color") or "white")
    outline = options.get("outline") or "black"
    stroke = options.get("outlinewidth", 2)
    if options.get("nooutline") or outline.lower() in {"none", "off"}:
        stroke, outline = 0, "black"
    stroke_color = _effect_color(outline)
    font_size = options.get("fontsize", 44)
    if not 0 <= stroke <= 12 or not 8 <= font_size <= 96:
        raise ValueError("Use a font size of 8–96 and an outline width of 0–12.")

    bg = "transparent" if options.get("transparent") else options.get("background", "")
    if bg:
        base = None
    canvas = _canvas_size(options["size"]) if options.get("size") else None
    if base is not None and not canvas:
        base.thumbnail((640, 640), Image.Resampling.LANCZOS)
        canvas = base.size
    width, height = canvas or (640, 640)
    # Lay out the completed text once. Re-centering each prefix makes it slide.
    pad = 4
    for size in range(font_size, 7, -1):
        font = text_font(text, size)
        lines = [
            "".join(token.value for token in line).rstrip()
            for paragraph in text.split("\n")
            for line in wrap_inline_text(
                paragraph, font, size, {}, max(1, width - 2 * (pad + stroke))
            )
        ]
        boxes = [font.getbbox(line or " ", stroke_width=stroke) for line in lines]
        widths = [math.ceil(box[2] - box[0]) for box in boxes]
        heights = [max(1, math.ceil(box[3] - box[1])) for box in boxes]
        gap = max(3, size // 6)
        block = sum(heights) + gap * (len(lines) - 1)
        if max(widths) + 2 * pad <= width and block + 2 * pad <= height:
            break
    else:
        raise ValueError(
            "That text doesn't fit. Use a larger canvas or a shorter message."
        )
    if not canvas:
        width, height = max(widths) + 2 * pad, block + 2 * pad
    canvas_image = _background(
        (width, height), base, bg or ("" if base else "transparent")
    )
    y = (height - block) // 2
    if position.startswith("top"):
        y = pad
    elif position.startswith("bottom"):
        y = height - block - pad
    origins = []
    for line_width, line_height, box in zip(widths, heights, boxes):
        x = (width - line_width) // 2
        if position.endswith("left"):
            x = pad
        elif position.endswith("right"):
            x = width - line_width - pad
        origins.append((x - box[0], y - box[1]))
        y += line_height + gap
    count = sum(map(len, lines))
    if width * height * (count + 1) > 32_000_000:
        raise ValueError("Use a smaller canvas or fewer characters.")
    output = [canvas_image]
    for stop in range(1, count + 1):
        frame = canvas_image.copy()
        draw = ImageDraw.Draw(frame)
        remaining = stop
        for line, origin in zip(lines, origins):
            draw.text(
                origin,
                line[:remaining],
                font=font,
                fill=color,
                stroke_width=stroke,
                stroke_fill=stroke_color,
            )
            remaining -= len(line)
            if remaining <= 0:
                break
        output.append(frame)
    return output


def _dvd_path(options: dict[str, Any]) -> list[tuple[float, float]]:
    """One seamless loop of normalized positions, including any requested hits."""

    def bounce(t: float) -> float:
        return abs(t % 2 - 1)

    if options.get("allcorners"):
        # Visit adjacent corners via a reflection off the opposite edge.
        corners = [(0, 0), (1, 0), (1, 1), (0, 1)]
        if random.getrandbits(1):
            corners.reverse()
        offset = random.randrange(4)
        path = []
        for i in range(72):
            segment, step = divmod(i, 18)
            start = corners[(offset + segment) % 4]
            end = corners[(offset + segment + 1) % 4]
            t = step / 18

            def axis(a: int, b: int) -> float:
                if a != b:
                    return a + (b - a) * t
                return abs(a - (1 - abs(2 * t - 1)))

            path.append((axis(start[0], end[0]), axis(start[1], end[1])))
        return path
    if options.get("corners"):
        x, y = random.randrange(2), random.randrange(2)
        return [(bounce(i / 36 + x), bounce(i / 36 + y)) for i in range(72)]
    # Whole numbers of round trips keep the loop continuous at frame zero.
    x, y = random.random() * 2, random.random() * 2
    vx, vy = random.choice(((1, 1), (1, 2), (2, 1), (1, 3)))
    return [(bounce(i * vx / 36 + x), bounce(i * vy / 36 + y)) for i in range(72)]


def _dvd(images: list[Image.Image], options: dict[str, Any]) -> list[Image.Image]:
    width, height = _canvas_size(options.get("size") or "480x270")
    bg = options.get("background", "")
    backdrop = None
    if options.get("firstbg") or bg.lower() == "image":
        if len(images) < 2:
            raise ValueError(
                "Provide the background first and a second image to bounce."
            )
        backdrop, images = images[0], images[1:]
        if bg.lower() == "image":
            bg = ""
    if options.get("transparent"):
        bg = "transparent"
    canvas = _background((width, height), backdrop, bg)
    radius = options.get("radius")
    if radius is not None:
        if not 1 <= radius < min(width, height) / 2:
            raise ValueError(
                "Radius must be positive and smaller than half the canvas."
            )
        bounds = (radius * 2, radius * 2)
    else:
        bounds = (width // 4, height // 4)
    output = [canvas.copy() for _ in range(72)]
    for image in images:
        box = image.getbbox()
        if box is None:
            raise ValueError("The DVD image is fully transparent.")
        image = image.crop(box)
        scale = min(bounds[0] / image.width, bounds[1] / image.height)
        sprite = image.resize(
            (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
            Image.Resampling.LANCZOS,
        )
        for i, (x, y) in enumerate(_dvd_path(options)):
            current = sprite
            if options.get("spin"):
                current = sprite.rotate(-5 * i, Image.Resampling.BICUBIC, expand=True)
                if current.width >= width or current.height >= height:
                    current = ImageOps.contain(current, (width - 1, height - 1))
            output[i].alpha_composite(
                current,
                (
                    round((width - current.width) * x),
                    round((height - current.height) * y),
                ),
            )
    return output


def _animated(
    effect: str, source: list[Image.Image], amount: float
) -> list[Image.Image]:
    width, height = source[0].size
    x, y = np.meshgrid(
        np.arange(width, dtype=np.float32), np.arange(height, dtype=np.float32)
    )
    dx, dy = x - width / 2, y - height / 2
    distance = np.maximum(np.hypot(dx, dy), 0.01)
    rng = np.random.default_rng(42)
    drift = (
        rng.random(((height + 5) // 6, (width + 5) // 6), dtype=np.float32)
        .repeat(6, 0)
        .repeat(6, 1)[:height, :width]
    )
    frames = []
    for i in range(32):
        im = source[i * len(source) // 32]
        t = i / 32
        angle = math.tau * t
        if effect == "rainbow":
            hue, saturation, light = im.convert("HSV").split()
            hue = hue.point([(v + i * 8) % 256 for v in range(256)])
            saturation = saturation.point([max(130, v) for v in range(256)])
            out = Image.merge("HSV", (hue, saturation, light)).convert("RGBA")
            out.putalpha(im.getchannel("A"))
        elif effect == "pendulum":
            out = im.rotate(
                amount * math.sin(angle),
                Image.Resampling.BICUBIC,
                center=(width / 2, 0),
            )
        elif effect == "jump":
            lift = abs(math.sin(angle))
            stretch = 0.67 + 0.12 * lift
            target = im.resize(
                (max(1, int(width * (1 - 0.18 * lift))), max(1, int(height * stretch))),
                Image.Resampling.BICUBIC,
            )
            out = Image.new("RGBA", im.size)
            out.alpha_composite(
                target,
                (
                    (width - target.width) // 2,
                    round(height - target.height - lift * height * amount / 100),
                ),
            )
        else:
            if effect == "wave":
                u, v = x, y + amount * np.sin(x * (math.tau / width) - angle)
            elif effect == "ripple":
                displacement = amount * np.sin(distance * 0.10 - angle)
                u, v = (
                    x + dx / distance * displacement,
                    y + dy / distance * displacement,
                )
            elif effect == "disintegrate":
                progress = i / 31
                shift = np.clip(progress * 2 - drift, 0, 1) ** 2
                u, v = (
                    x - shift * width * (1 + drift),
                    y + shift * height * (drift - 0.5),
                )
            else:
                u, v = (
                    x + rng.uniform(-amount, amount),
                    y + rng.uniform(-amount, amount),
                )
            out = Image.fromarray(
                cv2.remap(
                    np.asarray(im),
                    u.astype(np.float32),
                    v.astype(np.float32),
                    cv2.INTER_LINEAR,
                    borderMode=(
                        cv2.BORDER_REFLECT if effect == "shake" else cv2.BORDER_CONSTANT
                    ),
                )
            )
        frames.append(out)
    return frames


def _random_animation(
    effect: str, options: dict[str, Any], has_image: bool, has_second: bool
) -> dict[str, Any]:
    # Randomize compatible combinations, then honor explicitly supplied flags.
    color, contrast = random.choice(
        [
            ("white", "black"),
            ("#ffec80", "#3b224a"),
            ("#89ffde", "#142238"),
            ("#ffb3cf", "#33122e"),
            ("#202225", "#faf1e0"),
        ]
    )
    settings: dict[str, Any] = {"speed": round(random.uniform(0.6, 2.2), 2)}
    if effect == "typewriter":
        settings.update(
            text=random.choice(("fishie", "Hello world!", "Now typing…")),
            color=color,
            outline=contrast,
            outlinewidth=random.randint(1, 4),
            fontsize=random.randint(24, 52),
            position=random.choice(
                (
                    "top-left",
                    "top",
                    "top-right",
                    "left",
                    "center",
                    "right",
                    "bottom-left",
                    "bottom",
                    "bottom-right",
                )
            ),
        )
        if not has_image:
            settings["background"] = random.choice(("transparent", contrast))
            settings["size"] = random.choice(("480x160", "480x270", "320x240"))
    else:
        if "radius" not in options:
            settings["size"] = random.choice(("480x270", "320x320", "540x360"))
        size = _canvas_size(options.get("size") or settings.get("size") or "480x270")
        settings["radius"] = random.randint(min(size) // 12, min(size) // 4)
        settings["spin"] = bool(random.getrandbits(1))
        if not options.get("corners") and not options.get("allcorners"):
            path = random.choice(("corners", "allcorners", None))
            if path:
                settings[path] = True
        if not options.get("firstbg"):
            backgrounds = ["transparent", contrast, "black"]
            if has_second:
                backgrounds.append("image")
            settings["background"] = random.choice(backgrounds)
    return settings | options


def animate(
    effect: str,
    frames: list[Image.Image],
    delays: list[int],
    extra: list[Image.Image],
    options: dict[str, Any],
) -> EffectResult:
    if effect in {"dvd", "typewriter"} and options.get("fullrandom"):
        options = _random_animation(effect, options, bool(frames), bool(extra))
    speed = options.get("speed", 1)
    amount = options.get("amount", 12)
    if not 0.25 <= speed <= 4 or not 1 <= amount <= 50:
        raise ValueError("Speed must be 0.25–4 and amount must be 1–50.")
    if effect == "boomerang":
        if not 2 <= len(frames) <= 151:
            raise ValueError("Use an animation with 2–151 frames.")
        return _save_frames(
            frames + frames[-2:0:-1], delays + delays[-2:0:-1], filename=effect
        )
    interval = 50
    if effect == "typewriter":
        interval = 90
        if len(frames) > 1:
            # Use the GIF's frame durations, not a fixed FPS. Keep the final
            # text visible even if the source is shorter than the typing.
            frames[0].thumbnail((640, 640), Image.Resampling.LANCZOS)
            layers = _typewriter(Image.new("RGBA", frames[0].size), options)
            finish = min(sum(delays[:-1]), (len(layers) - 1) * interval / speed)
            elapsed = 0
            for i, frame in enumerate(frames):
                index = round(min(1, elapsed / max(1, finish)) * (len(layers) - 1))
                canvas = ImageOps.fit(frame, layers[0].size, Image.Resampling.LANCZOS)
                canvas.alpha_composite(layers[index])
                frames[i] = canvas
                elapsed += delays[i]
            return _save_frames(frames, delays, filename=effect)
        output = _typewriter(frames[0] if frames else None, options)
    elif effect == "dvd":
        output = _dvd([frames[0], *extra], options)
    elif effect in ("slideshow", "morph"):
        base = ImageOps.contain(frames[0], (384, 384), Image.Resampling.LANCZOS)
        if not extra:
            raise ValueError(f"{effect} needs at least two images.")
        images = [base] + [
            ImageOps.pad(im, base.size, Image.Resampling.LANCZOS) for im in extra
        ]
        if effect == "slideshow":
            output = images
            interval = 1500
        else:
            if len(images) != 2:
                raise ValueError("Morph takes exactly two images.")
            output = [base] + _morph(base, images[1]) + [images[1]]
            output += output[-2:0:-1]
    else:
        base = ImageOps.contain(frames[0], (384, 384), Image.Resampling.LANCZOS)
        sampled = [
            ImageOps.fit(frame, base.size)
            for frame in frames[:: max(1, len(frames) // 32)]
        ]
        output = _animated(effect, sampled, amount)
    timing = [max(20, round(interval / speed / 10) * 10)] * len(output)
    if effect == "typewriter":
        timing[-1] += 1200
    return _save_frames(output, timing, filename=effect)
