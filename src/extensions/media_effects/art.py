"""Local image kernels for the media pipeline. All results retain the input canvas."""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont

try:
    import fish_native
except ModuleNotFoundError:
    fish_native = None


SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "pixelsort": (
        "Sort bands of pixels by brightness, hue or saturation.",
        {"angle": 0, "sort": "brightness", "lower": 25, "upper": 230, "reverse": False},
    ),
    "quadart": (
        "Redraw detailed areas with smaller shapes.",
        {"type": "circle", "detail": 24},
    ),
    "emojimosaic": ("Rebuild an image from color-matched emojis.", {"size": 40}),
    "ascii": ("Draw a picture with ASCII characters.", {"size": 80, "color": True}),
    "mandalascope": ("Spin a mirrored kaleidoscope.", {"segments": 8, "zoom": 1.0}),
    "lightrays": (
        "Stretch bright details into rays.",
        {"strength": 0.7, "x": 50, "y": 50},
    ),
    "spheres": ("Rebuild an image with shaded spheres.", {"size": 16}),
    "tunnel": ("Wrap an image around a circular tunnel.", {"rotation": 0}),
    "detunnel": ("Unroll a circular image into a strip.", {"rotation": 0}),
    "wrap": (
        "Wrap a second image around the texture of the first.",
        {"relief": 0.4, "light": 0.5, "size": 75, "rotate": 0},
    ),
    "swappixels": ("Shuffle individual pixels.", {"seed": 1, "amount": 1.0}),
    "hidden": (
        "Hide a picture in a checkerboard pattern.",
        {"size": 8, "strength": 0.3},
    ),
}
RANGES: dict[str, dict[str, tuple[float, float]]] = {
    "pixelsort": {"angle": (-180, 180), "lower": (0, 255), "upper": (0, 255)},
    "quadart": {"detail": (1, 100)},
    "emojimosaic": {"size": (2, 100)},
    "ascii": {"size": (8, 180)},
    "mandalascope": {"segments": (2, 32), "zoom": (0.25, 4)},
    "lightrays": {"strength": (0, 3), "x": (0, 100), "y": (0, 100)},
    "spheres": {"size": (2, 64)},
    "tunnel": {"rotation": (-360, 360)},
    "detunnel": {"rotation": (-360, 360)},
    "wrap": {
        "relief": (0, 2),
        "light": (0, 1),
        "size": (1, 150),
        "rotate": (-360, 360),
    },
    "swappixels": {"seed": (0, 2_147_483_647), "amount": (0, 1)},
    "hidden": {"size": (1, 128), "strength": (0.05, 0.95)},
}
CHOICES = {
    "pixelsort": {"sort": ("brightness", "hue", "saturation")},
    "quadart": {"type": ("circle", "box")},
}
ANIMATED = {"mandalascope"}

_ASCII = " .:;-=+!o*%#@"


def _sample(frame: Image.Image, cols: int, rows: int) -> Image.Image:
    return frame.resize((max(1, cols), max(1, rows)), Image.Resampling.BOX)


def _ascii_grid(frame: Image.Image, size: int) -> tuple[np.ndarray, np.ndarray]:
    scale = size / max(frame.size)
    sample = _sample(
        frame, round(frame.width * scale), round(frame.height * scale * 0.5)
    )
    values = np.asarray(sample.convert("L"), dtype=np.uint16)
    pixels = np.asarray(sample)
    values = (values * pixels[:, :, 3]) // 255
    return pixels, (values * len(_ASCII)) // 256


def as_text(frame: Image.Image, size: int = 48) -> str:
    """Plain-text ASCII output for the text attachment variant."""
    _, indices = _ascii_grid(frame.convert("RGBA"), max(8, min(180, int(size))))
    return "\n".join("".join(_ASCII[i] for i in row) for row in indices)


@lru_cache(maxsize=1)
def _glyphs() -> np.ndarray:
    try:
        font = ImageFont.truetype("DejaVuSansMono-Bold.ttf", 16)
    except OSError:
        font = ImageFont.load_default(size=16)
    atlas = Image.new("L", (len(_ASCII) * 10, 20))
    draw = ImageDraw.Draw(atlas)
    for i, char in enumerate(_ASCII):
        draw.text((10 * i + 5, 10), char, anchor="mm", fill=255, font=font)
    return np.asarray(atlas).reshape(20, len(_ASCII), 10).transpose(1, 0, 2)


def _ascii(frame: Image.Image, size: int, color: bool) -> Image.Image:
    pixels, indices = _ascii_grid(frame, size)
    rows, cols = indices.shape
    mask = _glyphs()[indices].transpose(0, 2, 1, 3).reshape(rows * 20, cols * 10)
    rgb = Image.fromarray(mask).convert("RGB")
    if color:
        tint = np.maximum(70, pixels[:, :, :3])
        rgb = ImageChops.multiply(
            rgb, Image.fromarray(tint).resize(rgb.size, Image.Resampling.NEAREST)
        )
    rgb = rgb.resize(frame.size, Image.Resampling.LANCZOS)
    rgb.putalpha(frame.getchannel("A"))
    return rgb


# Spread glyphs across the gamut, including neutrals and darker shades.
_EMOJIS = (
    "🍎🍒🌹❤️🍅🍓🚗🍉🐞💃🎈🍄🌶🧡🔥🍑🍊🎃🦊🏀🦁🥕🍁🍕🍔"
    "⭐🌻🌞🍋🌕🌝🐤😀💛🍌👑🍯🎷🧀🌵🥦💚🥑🐸🌲🍀🍏🌏🐢🌴"
    "💎🌊🐬🧊🐳🐟💙🌀🫐🌐🦋🌎🔵🎵🍇🍆☂👾💜😈🔮🦄🌸🎀💖🌷"
    "🍩🧸🐻🐵🍪🥥🦉🐶🐚🍦🦴🐰👻💀🐔☁🐑🐭🐘🦝🦈🌚🐧🌑🎱🖤"
).replace("\ufe0f", "")


def _face_tiles() -> list[Image.Image]:
    """Small source-checkout fallback when the packaged emoji font is absent."""
    result = []
    for color in (
        "#fc3b45",
        "#ff8c17",
        "#ffcf1d",
        "#58c63c",
        "#159cd9",
        "#5a65ee",
        "#bf4bd6",
        "#f378ac",
        "#985b3d",
        "#ecead6",
        "#908f93",
        "#373033",
    ):
        tile = Image.new("RGBA", (32, 32))
        draw = ImageDraw.Draw(tile)
        draw.ellipse((1, 1, 30, 30), fill=color)
        draw.ellipse((8, 9, 11, 14), fill="#17181a")
        draw.ellipse((20, 9, 23, 14), fill="#17181a")
        draw.arc((8, 11, 23, 23), 12, 168, fill="#17181a", width=2)
        result.append(tile)
    return result


@lru_cache(maxsize=1)
def _emoji_atlas() -> tuple[np.ndarray, np.ndarray]:
    tiles = []
    try:
        # Noto Color Emoji uses a single fixed-size bitmap strike.
        font = ImageFont.truetype("NotoColorEmoji.ttf", 109)
        for emoji in _EMOJIS:
            tile = Image.new("RGBA", (160, 160))
            ImageDraw.Draw(tile).text(
                (80, 80), emoji, font=font, anchor="mm", embedded_color=True
            )
            box = tile.getbbox()
            if box:
                tiles.append(tile.crop(box).resize((32, 32), Image.Resampling.LANCZOS))
    except (OSError, ValueError):
        tiles = []
    if not tiles:
        tiles = _face_tiles()
    colors = np.array(
        [t.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0)) for t in tiles],
        dtype=np.uint8,
    )
    return np.stack([np.asarray(tile) for tile in tiles]), _lab(
        colors.reshape(-1, 1, 4)
    )


def _lab(colors: np.ndarray) -> np.ndarray:
    return (
        cv2.cvtColor(colors[:, :, :3], cv2.COLOR_RGB2LAB)
        .reshape(-1, 3)
        .astype(np.float32)
    )


@lru_cache(maxsize=8)
def _emoji_tiles(side: int) -> np.ndarray:
    # Downsample the ~100 sprites once, not thousands of assembled tiles
    # for every video frame.
    atlas, _ = _emoji_atlas()
    if side == 32:
        return atlas
    return np.stack(
        [
            np.asarray(
                Image.fromarray(tile).resize((side, side), Image.Resampling.LANCZOS)
            )
            for tile in atlas
        ]
    )


def _mosaic(frame: Image.Image, size: int) -> Image.Image:
    scale = size / max(frame.size)
    cells = _sample(frame, round(frame.width * scale), round(frame.height * scale))
    _, palette = _emoji_atlas()
    _, matches = cv2.batchDistance(
        _lab(np.asarray(cells)), palette, cv2.CV_32F, normType=cv2.NORM_L2SQR, K=1
    )
    side = min(32, max(2, math.ceil(1 / scale)))
    indexes = np.asarray(matches, dtype=np.intp).reshape(cells.height, cells.width)
    tiles = _emoji_tiles(side)[indexes]
    image = tiles.transpose(0, 2, 1, 3, 4).reshape(
        cells.height * side, cells.width * side, 4
    )
    result = Image.fromarray(image).resize(frame.size, Image.Resampling.LANCZOS)
    result.putalpha(ImageChops.multiply(result.getchannel("A"), frame.getchannel("A")))
    return result


def _pixel_sort(frame: Image.Image, opts: dict[str, Any]) -> Image.Image:
    # Normalize steep lines to horizontal and reflect negative slopes. The
    # native loop can then walk every pixel once without rotating the image.
    angle = math.radians(opts["angle"])
    dx, dy = math.cos(angle), math.sin(angle)
    steep = abs(dx) < abs(dy)
    if steep:
        dx, dy = dy, dx
    slope = dy / dx
    reverse = opts["reverse"] != (dx < 0)
    low, high = sorted((opts["lower"], opts["upper"]))
    pixels = np.asarray(frame)
    if steep:
        pixels = pixels.transpose(1, 0, 2)
    if slope < 0:
        pixels = pixels[::-1]
    h, w = pixels.shape[:2]
    if opts["sort"] == "brightness":
        keys = cv2.cvtColor(pixels, cv2.COLOR_RGBA2GRAY)
    else:
        keys = cv2.cvtColor(pixels[:, :, :3], cv2.COLOR_RGB2HSV_FULL)[
            :, :, 0 if opts["sort"] == "hue" else 1
        ]
    if fish_native is not None and hasattr(fish_native, "pixel_sort"):
        sorted_data = fish_native.pixel_sort(
            pixels.tobytes(), (w, h), keys.tobytes(), abs(slope), (low, high), reverse
        )
        result = np.frombuffer(sorted_data, dtype=np.uint8).reshape(h, w, 4)
    else:
        result = pixels.copy()
        offsets = np.floor(np.arange(w) * abs(slope) + 0.5).astype(int)
        columns = np.arange(w)
        mask = (keys >= low) & (keys <= high) & (pixels[:, :, 3] > 0)
        if reverse:
            keys = 255 - keys
        for y in range(-offsets[-1], h):
            start, end = offsets.searchsorted((-y, h - y))
            xs = columns[start:end]
            ys = y + offsets[start:end]
            edges = np.flatnonzero(np.diff(mask[ys, xs], prepend=False, append=False))
            for a, b in edges.reshape(-1, 2):
                if b - a > 1:
                    row, col = ys[a:b], xs[a:b]
                    order = np.argsort(keys[row, col], kind="stable")
                    result[row, col] = pixels[row[order], col[order]]
    if slope < 0:
        result = result[::-1]
    if steep:
        result = result.transpose(1, 0, 2)
    return Image.fromarray(result)


def _quad(frame: Image.Image, detail: int, circles: bool) -> Image.Image:
    # Average premultiplied colours so hidden RGB doesn't tint the visible blocks.
    frame = frame.convert("RGBa")
    if fish_native is not None and hasattr(fish_native, "quad_art"):
        data = fish_native.quad_art(frame.tobytes(), frame.size, detail, circles)
        return Image.frombytes("RGBa", frame.size, data).convert("RGBA")
    result = np.zeros((frame.height, frame.width, 4), dtype=np.uint8)
    pixels = np.asarray(frame)
    blocks = [(0, 0, *frame.size)]
    while blocks:
        x, y, right, bottom = blocks.pop()
        w, h = right - x, bottom - y
        mean, std = cv2.meanStdDev(pixels[y:bottom, x:right])
        if min(w, h) >= 6 and std.max() > detail:
            mid_x, mid_y = x + w // 2, y + h // 2
            blocks.extend(
                (
                    (x, y, mid_x, mid_y),
                    (mid_x, y, right, mid_y),
                    (x, mid_y, mid_x, bottom),
                    (mid_x, mid_y, right, bottom),
                )
            )
        else:
            color = np.floor(mean.flatten() + 0.5)
            if circles:
                dy, dx = np.ogrid[:h, :w]
                inside = (
                    ((2 * dx + 1) / w - 1) ** 2 + ((2 * dy + 1) / h - 1) ** 2
                ) <= 1
                result[y:bottom, x:right][inside] = color
            else:
                result[y:bottom, x:right] = color
    return Image.frombytes("RGBa", frame.size, result.tobytes()).convert("RGBA")


def _rays(frame: Image.Image, opts: dict[str, Any]) -> Image.Image:
    # Sum progressively enlarged highlights at half resolution, screen-blend
    # over the original and retain the original alpha channel.
    w, h = max(1, frame.width // 2), max(1, frame.height // 2)
    px, py = (w - 1) * opts["x"] / 100, (h - 1) * opts["y"] / 100
    photo = np.asarray(frame.convert("RGB"))
    source = (
        cv2.resize(np.asarray(frame), (w, h), interpolation=cv2.INTER_AREA).astype(
            np.float32
        )
        / 255
    )
    bright = source[:, :, :3] ** 3 * source[:, :, 3:4]
    rays = np.zeros_like(bright)
    for i in range(1, 17):
        matrix = cv2.getRotationMatrix2D((px, py), 0, 1 + i / 20)
        rays += cv2.warpAffine(bright, matrix, (w, h)) * (17 - i)
    rays = cv2.resize(rays, (frame.width, frame.height)) * opts["strength"] / 136
    rgb = 255 - (255 - photo) * np.maximum(0, 1 - rays)
    result = Image.fromarray(np.rint(rgb).astype(np.uint8))
    result.putalpha(frame.getchannel("A"))
    return result


def _spheres(frame: Image.Image, size: int) -> Image.Image:
    scale = size / max(frame.size)
    cells = _sample(frame, round(frame.width * scale), round(frame.height * scale))
    colors = np.asarray(cells)
    side = min(40, max(6, math.ceil(1 / scale)))
    y, x = (np.mgrid[:side, :side].astype(np.float32) - (side - 1) * 0.5) / (
        side * 0.49
    )
    radius = x * x + y * y
    z = np.sqrt(np.maximum(0, 1 - radius))
    shade = (0.42 + 0.69 * np.maximum(0, z * 0.83 - x * 0.32 - y * 0.48))[:, :, None]
    highlight = (90 * np.exp(-((x + 0.34) ** 2 + (y + 0.43) ** 2) * 22))[:, :, None]
    tiles = np.empty((cells.height, cells.width, side, side, 4), dtype=np.uint8)
    for i, row in enumerate(colors):
        tiles[i, :, :, :, :3] = np.clip(
            row[:, None, None, :3] * shade + highlight, 0, 255
        )
        tiles[i, :, :, :, 3] = row[:, None, None, 3] * (radius < 1)
    mosaic = tiles.transpose(0, 2, 1, 3, 4).reshape(
        cells.height * side, cells.width * side, 4
    )
    return Image.fromarray(mosaic).resize(frame.size, Image.Resampling.LANCZOS)


def _polar(
    effect: str, frame: Image.Image, opts: dict[str, Any], progress: float
) -> Image.Image:
    w, h = frame.size
    x = (np.arange(w, dtype=np.float32) + 0.5) / w
    y = (np.arange(h, dtype=np.float32)[:, None] + 0.5) / h
    rotation = math.radians(opts.get("rotation", 0))
    if effect == "detunnel":
        theta = x * math.tau + rotation
        mx = (0.5 + 0.5 * y * np.cos(theta)) * w - 0.5
        my = (0.5 + 0.5 * y * np.sin(theta)) * h - 0.5
    else:
        dx, dy = x * 2 - 1, y * 2 - 1
        radius = np.sqrt(dx * dx + dy * dy)
        angle = np.arctan2(dy, dx)
        if effect == "tunnel":
            mx = ((angle - rotation) / math.tau % 1) * w - 0.5
            my = radius * h - 0.5
        else:
            span = math.tau / opts["segments"]
            # Mirrored wedges turn together; sample a new part of the image
            # over the cycle rather than simply rotating a fixed output.
            theta = (
                np.abs((angle + span * progress) % span - span / 2)
                + math.tau * progress
            )
            radius *= 0.5 / opts["zoom"]
            mx = (0.5 + radius * np.cos(theta)) * w - 0.5
            my = (0.5 + radius * np.sin(theta)) * h - 0.5
    result = cv2.remap(
        np.asarray(frame),
        mx.astype(np.float32, copy=False),
        my.astype(np.float32, copy=False),
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REFLECT_101,
    )
    return Image.fromarray(result)


def _wrap(frame: Image.Image, second: Image.Image, opts: dict[str, Any]) -> Image.Image:
    w, h = frame.size
    gray = cv2.cvtColor(np.asarray(frame), cv2.COLOR_RGBA2GRAY).astype(np.float32) / 255
    sigma = max(1, min(w, h) / 45)
    smooth = cv2.GaussianBlur(gray, (0, 0), sigma)
    amount = sigma * opts["relief"] * 3
    x = (
        np.arange(w, dtype=np.float32)
        - (w - 1) / 2
        + amount * cv2.Sobel(smooth, cv2.CV_32F, 1, 0)
    )
    y = (
        np.arange(h, dtype=np.float32)[:, None]
        - (h - 1) / 2
        + amount * cv2.Sobel(smooth, cv2.CV_32F, 0, 1)
    )
    scale = 100 / opts["size"] * max(second.width / w, second.height / h)
    angle = math.radians(opts["rotate"])
    a, b = math.cos(angle) * scale, math.sin(angle) * scale
    mx = x * a - y * b + (second.width - 1) / 2
    my = x * b + y * a + (second.height - 1) / 2
    logo = cv2.remap(
        np.asarray(second.convert("RGBA")),
        mx,
        my,
        cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_CONSTANT,
    )
    light = (1 + opts["light"] * (gray - 0.5) * 1.5)[:, :, None]
    logo[:, :, :3] = np.clip(logo[:, :, :3] * light, 0, 255)
    output = Image.alpha_composite(frame, Image.fromarray(logo))
    output.putalpha(frame.getchannel("A"))
    return output


def render(
    effect: str,
    frame: Image.Image,
    options: dict[str, Any],
    progress: float,
    second: Image.Image | None = None,
) -> Image.Image:
    """Render one bounded RGBA frame; progress runs from 0 to 1."""
    opts = {**SPECS[effect][1], **options}
    if frame.mode != "RGBA":
        frame = frame.convert("RGBA")
    if effect == "pixelsort":
        return _pixel_sort(frame, opts)
    if effect == "quadart":
        return _quad(frame, opts["detail"], opts["type"] == "circle")
    if effect == "emojimosaic":
        return _mosaic(frame, opts["size"])
    if effect == "ascii":
        return _ascii(frame, opts["size"], opts["color"])
    if effect == "spheres":
        return _spheres(frame, opts["size"])
    if effect == "lightrays":
        return _rays(frame, opts)
    if effect in {"tunnel", "detunnel", "mandalascope"}:
        return _polar(effect, frame, opts, progress)
    if effect == "wrap":
        if second is None:
            raise ValueError("Provide a second image to wrap.")
        return _wrap(frame, second, opts)
    if effect == "swappixels":
        pixels = np.array(frame)
        # A packed pixel is a scalar, avoiding an ndarray swap for every pixel.
        flat = pixels.view(np.uint32).ravel()
        rng = np.random.default_rng(opts["seed"])
        if opts["amount"] == 1:
            rng.shuffle(flat, axis=0)
        else:
            indices = rng.choice(
                len(flat), size=round(len(flat) * opts["amount"]), replace=False
            )
            flat[indices] = flat[rng.permutation(indices)]
        return Image.fromarray(pixels)
    if effect == "hidden":
        size = opts["size"]
        y, x = np.ogrid[: frame.height, : frame.width]
        board = (((x // size) + (y // size)) % 2 * 255).astype(np.uint8)
        out = Image.blend(
            Image.fromarray(board).convert("RGBA"), frame, opts["strength"]
        )
        out.putalpha(frame.getchannel("A"))
        return out
    raise ValueError("Unknown art effect.")
