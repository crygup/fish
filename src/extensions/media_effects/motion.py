"""Parametric distortions and motion variants for the shared frame renderer."""

from __future__ import annotations

import math
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageOps

from . import processing as fx

SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "motionblur": (
        "Blur along an angle.",
        {"radius": 12, "angle": 0.0, "vertical": False},
    ),
    "radialblur": ("Spin the image around its center during exposure.", {"radius": 12}),
    "zoomblur": ("Blur outward from the center.", {"radius": 12}),
    "crophexagon": ("Crop a hexagon.", {}),
    "croprounded": ("Round the corners of an image.", {"radius": 15}),
    "croppolygon": ("Crop a regular polygon.", {"sides": 5}),
    "stretch": ("Scale width and height independently.", {"width": 1.5, "height": 1.0}),
    "skew": ("Slant media horizontally and vertically.", {"x": 20.0, "y": 0.0}),
    "rotate3d": (
        "Rotate in perspective with pan, tilt and roll.",
        {"pan": 25.0, "tilt": 15.0, "roll": 0.0},
    ),
    "dance": ("Squash and stretch to a beat.", {"bpm": 120, "amount": 20}),
    "wobble": ("Wobble like jelly.", {"amount": 12}),
    "waves": (
        "Move a sine wave across the image.",
        {
            "amplitude": 10,
            "length": 100,
            "speed": 1.0,
            "direction": "horizontal",
            "still": False,
        },
    ),
    "inout": ("Zoom through nested copies and back.", {"amount": 5.0}),
    "outin": ("Zoom out of nested copies and back.", {"amount": 5.0}),
    "multiply": (
        "Repeat an image in a grid.",
        {"grid": 3, "mirror": False, "rotate": False, "seed": 1},
    ),
    "layer": ("Tile an image with mirrored copies.", {"grid": 3}),
    "sidetoside": ("Flip back and forth horizontally.", {}),
    "uptodown": ("Flip back and forth vertically.", {}),
    "slide": (
        "Scroll continuously across the edges.",
        {"direction": "left", "speed": 1},
    ),
    "invertlab": ("Invert lightness or LAB color channels.", {"channels": "l"}),
    "invertrgba": ("Invert selected RGBA channels.", {"channels": "r"}),
    "huegrade": (
        "Shift colors in a chosen color space.",
        {
            "space": "hsv",
            "degrees": 120.0,
            "gain": 1.0,
            "gamma": 1.0,
            "saturation": 1.0,
            "offset": 0,
        },
    ),
    "curves": (
        "Adjust a channel using shadow, midpoint and highlight values.",
        {"channel": "rgb", "low": 0, "mid": 180, "high": 255},
    ),
    "contrastmultiply": (
        "Scale contrast around mid-gray, including negative values.",
        {"amount": 1.5},
    ),
    "pinchpunch": ("Pinch or push around a point.", {"amount": 0.6, "x": 50, "y": 50}),
}

RANGES = {
    **{k: {"radius": (1, 50)} for k in ("radialblur", "zoomblur")},
    "motionblur": {"radius": (1, 50), "angle": (-180, 180)},
    "croprounded": {"radius": (1, 50)},
    "croppolygon": {"sides": (3, 24)},
    "stretch": {"width": (0.1, 3), "height": (0.1, 3)},
    "skew": {"x": (-60, 60), "y": (-60, 60)},
    "rotate3d": {k: (-180, 180) for k in ("pan", "tilt", "roll")},
    "dance": {"bpm": (40, 240), "amount": (1, 45)},
    "wobble": {"amount": (1, 45)},
    "waves": {"amplitude": (1, 100), "length": (4, 512), "speed": (0, 6)},
    "inout": {"amount": (1.1, 12)},
    "outin": {"amount": (1.1, 12)},
    "multiply": {"grid": (2, 12), "seed": (0, 65535)},
    "layer": {"grid": (2, 12)},
    "slide": {"speed": (1, 4)},
    "huegrade": {
        "degrees": (-360, 360),
        "gain": (0.5, 2),
        "gamma": (0.25, 3),
        "saturation": (0, 2),
        "offset": (-80, 80),
    },
    "curves": {"low": (0, 255), "mid": (0, 255), "high": (0, 255)},
    "contrastmultiply": {"amount": (-3, 3)},
    "pinchpunch": {"amount": (-1, 1), "x": (0, 100), "y": (0, 100)},
}
CHOICES = {
    "waves": {"direction": ("horizontal", "vertical", "both")},
    "slide": {"direction": ("up", "down", "left", "right")},
    "huegrade": {"space": ("rgb", "hsl", "hsv", "yiq")},
    "curves": {"channel": ("r", "g", "b", "a", "rgb")},
}
ANIMATED = {
    "dance",
    "wobble",
    "waves",
    "inout",
    "outin",
    "sidetoside",
    "uptodown",
    "slide",
}


def _grade(frame: Image.Image, effect: str, o: dict[str, Any]) -> Image.Image:
    arr = np.array(frame)
    if effect == "contrastmultiply":
        arr[:, :, :3] = np.clip(
            (arr[:, :, :3].astype(np.float32) - 127.5) * o["amount"] + 127.5, 0, 255
        )
    elif effect == "huegrade":
        rgb = arr[:, :, :3].astype(np.float32) / 255
        angle = o["degrees"]
        space = o["space"]
        if space in ("hsl", "hsv"):
            hsl = space == "hsl"
            colors = cv2.cvtColor(rgb, cv2.COLOR_RGB2HLS if hsl else cv2.COLOR_RGB2HSV)
            colors[:, :, 0] = (colors[:, :, 0] + angle) % 360
            rgb = cv2.cvtColor(colors, cv2.COLOR_HLS2RGB if hsl else cv2.COLOR_HSV2RGB)
        elif space == "yiq":
            yiq = np.asarray(
                [
                    [0.299, 0.587, 0.114],
                    [0.596, -0.274, -0.322],
                    [0.211, -0.523, 0.312],
                ],
                dtype=np.float32,
            )
            c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
            rot = np.asarray([[1, 0, 0], [0, c, -s], [0, s, c]], dtype=np.float32)
            rgb = cv2.transform(rgb, np.linalg.inv(yiq) @ rot @ yiq)
        else:
            rgb = (
                (rgb + np.asarray([1, 2, 3], dtype=np.float32) * angle / 360) % 1.0
                if angle
                else rgb
            )
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)[:, :, None]
        rgb = np.clip(gray + (rgb - gray) * o["saturation"], 0, 1)
        arr[:, :, :3] = np.clip(
            255 * o["gain"] * rgb ** (1 / o["gamma"]) + o["offset"], 0, 255
        )
    else:
        lab = effect == "invertlab"
        space = "lab" if lab else "rgba"
        channels = str(o.get("channel", o.get("channels", ""))).casefold()
        if not channels or not set(channels) <= set(space):
            raise ValueError(f"Choose channels from {space.upper()}.")
        pixels = cv2.cvtColor(arr[:, :, :3], cv2.COLOR_RGB2LAB) if lab else arr
        lut = (
            np.interp(
                np.arange(256), [0, 128, 255], [o["low"], o["mid"], o["high"]]
            ).astype(np.uint8)
            if effect == "curves"
            else np.arange(255, -1, -1, dtype=np.uint8)
        )
        for channel in set(channels):
            i = space.index(channel)
            pixels[:, :, i] = cv2.LUT(pixels[:, :, i], lut)
        if lab:
            arr[:, :, :3] = cv2.cvtColor(pixels, cv2.COLOR_LAB2RGB)
    return Image.fromarray(arr)


def _perspective(frame: Image.Image, o: dict[str, Any]) -> Image.Image:
    w, h = frame.size
    pan, tilt, roll = (math.radians(o[n]) for n in ("pan", "tilt", "roll"))
    cp, ct, cr = map(math.cos, (pan, tilt, roll))
    sp, st, sr = map(math.sin, (pan, tilt, roll))
    src = np.asarray([[0, 0], [w, 0], [w, h], [0, h]], dtype=np.float32)
    dst = []
    for x, y in src - [w / 2, h / 2]:
        z = -x * sp + y * st * cp
        u, v = x * cp + y * st * sp, y * ct
        scale = 1 / (1 + z / (2 * max(w, h)))
        dst.append(
            [w / 2 + (u * cr - v * sr) * scale, h / 2 + (u * sr + v * cr) * scale]
        )
    mat = cv2.getPerspectiveTransform(src, np.asarray(dst, dtype=np.float32))
    return Image.fromarray(cv2.warpPerspective(np.asarray(frame), mat, (w, h)))


def _blur(frame: Image.Image, effect: str, o: dict[str, Any]) -> Image.Image:
    w, h = frame.size
    source = np.asarray(frame)
    radius = o["radius"]
    if effect == "motionblur":
        k = np.zeros((radius * 2 + 1,) * 2, np.float32)
        angle = math.radians(90 if o["vertical"] else o["angle"])
        x, y = round(radius * math.cos(angle)), round(radius * math.sin(angle))
        cv2.line(k, (radius - x, radius - y), (radius + x, radius + y), (1.0,))
        return Image.fromarray(cv2.filter2D(source, -1, k / k.sum()))
    out = np.zeros(source.shape, np.float32)
    for i in range(13):
        t = i / 12
        angle, scale = (
            ((t - 0.5) * radius, 1)
            if effect == "radialblur"
            else (0, 1 + t * radius / 50)
        )
        mat = cv2.getRotationMatrix2D((w / 2, h / 2), angle, scale)
        cv2.accumulate(
            cv2.warpAffine(source, mat, (w, h), borderMode=cv2.BORDER_REFLECT), out
        )
    return Image.fromarray((out / 13).astype(np.uint8))


def render(
    effect: str,
    frame: Image.Image,
    o: dict[str, Any],
    progress: float,
    second: Image.Image | None = None,
) -> Image.Image:
    w, h = frame.size
    phase = 2 * math.pi * progress
    if effect in {"invertrgba", "invertlab", "contrastmultiply", "huegrade", "curves"}:
        return _grade(frame, effect, o)
    if effect.endswith("blur"):
        return _blur(frame, effect, o)
    if effect.startswith("crop"):
        mask = Image.new("L", frame.size)
        draw = ImageDraw.Draw(mask)
        if effect == "croprounded":
            draw.rounded_rectangle(
                (0, 0, w - 1, h - 1), min(w, h) * o["radius"] / 100, fill=255
            )
        else:
            size = min(w, h)
            mask = Image.new("L", (size, size))
            frame = ImageOps.fit(frame, mask.size)
            ImageDraw.Draw(mask).regular_polygon(
                (size / 2, size / 2, size / 2), n_sides=o.get("sides", 6), fill=255
            )
        result = frame.copy()
        result.putalpha(ImageChops.multiply(frame.getchannel("A"), mask))
        return result
    if effect == "stretch":
        size = (max(1, round(w * o["width"])), max(1, round(h * o["height"])))
        if max(size) > 8192 or size[0] * size[1] > 12_000_000:
            raise ValueError("Choose smaller stretch factors.")
        return frame.resize(size, Image.Resampling.LANCZOS)
    if effect == "rotate3d":
        return _perspective(frame, o)
    if effect == "skew":
        x, y = map(lambda d: math.tan(math.radians(d)), (o["x"], o["y"]))
        return frame.transform(
            (w, h),
            Image.Transform.AFFINE,
            (1, -x, x * h / 2, -y, 1, y * w / 2),
            Image.Resampling.BICUBIC,
        )
    if effect in {"sidetoside", "uptodown"}:
        return (
            (ImageOps.flip(frame) if effect == "uptodown" else ImageOps.mirror(frame))
            if progress >= 0.5
            else frame
        )
    if effect == "slide":
        dx, dy = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}[
            o["direction"]
        ]
        t = progress * o["speed"]
        return ImageChops.offset(frame, round(dx * w * t), round(dy * h * t))
    if effect in {"inout", "outin"}:
        return fx._recursive_zoom_frame(
            frame,
            o["amount"]
            ** ((1 + (-1 if effect == "inout" else 1) * math.cos(phase)) / 2),
        )
    if effect in {"multiply", "layer"}:
        n = min(w, h, o["grid"])
        rng = np.random.default_rng(o.get("seed", 1))
        out = Image.new("RGBA", frame.size)
        tile = frame.resize(
            (math.ceil(w / n), math.ceil(h / n)), Image.Resampling.LANCZOS
        )
        for i in range(n):
            for j in range(n):
                im = tile
                if effect == "layer" or o.get("mirror"):
                    if i % 2:
                        im = ImageOps.mirror(im)
                    if j % 2:
                        im = ImageOps.flip(im)
                if o.get("rotate"):
                    im = im.rotate(int(rng.integers(4)) * 90, expand=True).resize(
                        tile.size
                    )
                out.paste(im, (i * tile.width, j * tile.height))
        return out
    if effect == "dance":
        beat = o["_seconds"] * o["bpm"] / 60
        amount = o["amount"] / 100
        x = 1 - amount * (0.5 + 0.5 * math.sin(math.tau * beat))
        y = 2 - amount - x
        im = frame.resize(
            (max(1, round(w * x)), max(1, round(h * y))), Image.Resampling.BICUBIC
        )
        out = Image.new("RGBA", frame.size)
        out.paste(
            im,
            (
                round((w - im.width) * (0.5 + 0.5 * math.sin(math.pi * beat))),
                h - im.height,
            ),
        )
        return out
    y, x = np.indices((h, w), np.float32)
    if effect == "pinchpunch":
        dx = x - w * o["x"] / 100
        dy = y - h * o["y"] / 100
        factor = (
            np.clip(1 - np.hypot(dx, dy) / (min(w, h) * 0.5), 0, 1) ** 2 * o["amount"]
        )
        x += dx * factor
        y += dy * factor
    elif effect == "waves":
        shift = math.tau / o["length"]
        t = phase * o["speed"]
        if o["direction"] != "vertical":
            x += o["amplitude"] * np.sin(y * shift + t)
        if o["direction"] != "horizontal":
            y += o["amplitude"] * np.sin(x * shift + t)
    else:
        x += np.sin(y * math.tau / h + phase) * w * o["amount"] / 200
        y += np.cos(x * math.tau / w + phase) * h * o["amount"] / 200
    return Image.fromarray(
        cv2.remap(
            np.asarray(frame), x, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT
        )
    )
