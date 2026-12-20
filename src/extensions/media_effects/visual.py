"""Local color grades, stylization and motion effects for the media pipeline."""

from __future__ import annotations

import math
from io import BytesIO
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageOps

from .fonts import load_effect_font

MAX_CUBE_BYTES = 12 * 1024**2
SPECS: dict[str, tuple[str, dict[str, Any]]] = {
    "chromakey": (
        "Remove a color, or the dominant color if omitted.",
        {"color": "auto", "threshold": 10, "softness": 3},
    ),
    "opacity": ("Set the opacity of an image or clip.", {"opacity": 50}),
    "gradientmap": (
        "Recolor shadows through highlights along a gradient.",
        {"colors": "#151034 #ed2674 #ffda7c", "reverse": False},
    ),
    "lut": (
        "Grade colors with a preset or an attached .cube file.",
        {"preset": "cinematic", "strength": 1.0},
    ),
    "acid": ("Scramble the color palette.", {"levels": 6, "seed": 0, "amount": 0.9}),
    "derain": ("Reinterpret RGB channels as hue, saturation and brightness.", {}),
    "rain": ("Add a rainbow tint.", {"amount": 0.45, "vertical": False}),
    "raingold": ("Give highlights a golden rainbow tint.", {"amount": 0.7}),
    "recolor": ("Boost muted colors and local contrast.", {"amount": 1.0}),
    "solarize": ("Invert colors above a threshold.", {"threshold": 128}),
    "swapcolors": ("Shuffle each pixel's color channels.", {"seed": 0, "alpha": False}),
    "swaprgba": (
        "Reorder channels, for example bgra to swap red and blue.",
        {"order": "bgra"},
    ),
    "vaporwave": ("Apply pink and teal tones with scanlines.", {"amount": 0.8}),
    "cartoon": ("Flatten colors and ink the outlines.", {"levels": 8}),
    "charcoal": ("Draw a charcoal sketch.", {"amount": 1.0}),
    "artistic": ("Create a painting with embossed brush strokes.", {"amount": 1.0}),
    "edgedetect": (
        "Trace edges over black or the original colors.",
        {"amount": 1.0, "overlay": False},
    ),
    "emboss": ("Create a raised relief.", {"amount": 1.0}),
    "glow": ("Bloom the bright parts of the image.", {"radius": 14, "amount": 1.0}),
    "popart": ("Make a four-panel pop art print.", {}),
    "flash": ("Pulse between normal and inverted colors.", {"amount": 0.8}),
    "mitosis": ("Stretch and split a picture into two.", {"vertical": False}),
    "scramble": ("Shuffle tiles around the canvas.", {"grid": 5, "seed": 0}),
    "tiledice": ("Randomly rotate each tile.", {"grid": 5, "seed": 0}),
    "offset": (
        "Move the image in pixels and wrap the edges.",
        {"x": 50, "y": 0, "background": "wrap"},
    ),
    "timecode": (
        "Stamp the playback time on the picture.",
        {"position": "bottom-right", "fps": 30},
    ),
    "android": (
        "Degrade the picture like an old phone recording.",
        {"width": 144, "quality": 10},
    ),
    "tvsimulator": (
        "Simulate a television losing horizontal sync.",
        {"amount": 0.45, "detail": 5},
    ),
}

RANGES: dict[str, dict[str, tuple[float, float]]] = {
    "chromakey": {"threshold": (0, 100), "softness": (0, 50)},
    "opacity": {"opacity": (0, 100)},
    "lut": {"strength": (0, 1)},
    "acid": {"levels": (2, 32), "seed": (0, 65535), "amount": (0, 1)},
    "rain": {"amount": (0, 1)},
    "raingold": {"amount": (0, 1)},
    "recolor": {"amount": (0, 2)},
    "solarize": {"threshold": (0, 255)},
    "swapcolors": {"seed": (0, 65535)},
    "vaporwave": {"amount": (0, 1)},
    "cartoon": {"levels": (2, 32)},
    "charcoal": {"amount": (0, 2)},
    "artistic": {"amount": (0, 2)},
    "edgedetect": {"amount": (0, 5)},
    "emboss": {"amount": (0, 3)},
    "glow": {"radius": (1, 64), "amount": (0, 3)},
    "flash": {"amount": (0, 1)},
    "scramble": {"grid": (2, 32), "seed": (0, 65535)},
    "tiledice": {"grid": (2, 32), "seed": (0, 65535)},
    "offset": {"x": (-4096, 4096), "y": (-4096, 4096)},
    "timecode": {"fps": (1, 120)},
    "android": {"width": (32, 480), "quality": (1, 50)},
    "tvsimulator": {"amount": (0, 1), "detail": (1, 20)},
}
CHOICES: dict[str, dict[str, tuple[str, ...]]] = {
    "lut": {"preset": ("cinematic", "warm", "cool", "faded", "mono")},
    "timecode": {
        "position": ("top-left", "top-right", "bottom-left", "bottom-right", "center")
    },
}
ANIMATED = {"flash", "mitosis", "timecode", "tvsimulator"}


def _rgb(value: str) -> tuple[int, int, int]:
    try:
        if len(value) in {3, 6} and all(c in "0123456789abcdefABCDEF" for c in value):
            value = "#" + value
        r, g, b, *_ = ImageColor.getrgb(value)
        return r, g, b
    except ValueError as exc:
        raise ValueError(
            f"Unknown color: {value[:40]}. Use a CSS color or hex value."
        ) from exc


def _chromakey(frame: Image.Image, options: dict[str, Any]) -> Image.Image:
    color = options["color"].casefold()
    if color == "auto":
        # Pick one key across the clip; ignore invisible pixels in transparent images.
        if "_key" not in options:
            sample = frame.copy()
            sample.thumbnail((192, 192), Image.Resampling.NEAREST)
            samples = np.asarray(sample)
            opaque = samples[samples[:, :, 3] > 0, :3]
            if not len(opaque):
                return frame.copy()
            # Quantize only to find the largest cluster, then use its actual RGB.
            bins = opaque.astype(np.int32) // 8 @ np.array([1024, 32, 1], np.int32)
            mode = np.bincount(bins, minlength=32768).argmax()
            options["_key"] = tuple(
                opaque[bins == mode].mean(axis=0).round().astype(int).tolist()
            )
        key = options["_key"]
    else:
        key = _rgb(color)
    # Max channel distance keeps exact-match removal lossless at zero threshold.
    d = ImageChops.difference(frame.convert("RGB"), Image.new("RGB", frame.size, key))
    red, green, blue = d.split()
    distance = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    cutoff = round(options["threshold"] * 255 / 100)
    ramp = max(1, round(options["softness"] * 255 / 100))
    mask = distance.point(
        [min(255, max(0, round((x - cutoff) * 255 / ramp))) for x in range(256)]
    )
    result = frame.copy()
    result.putalpha(ImageChops.multiply(frame.getchannel("A"), mask))
    return result


def _gradient(colors: str, reverse: bool = False) -> np.ndarray:
    """Parse stops such as 'black #ff0077,0.4 white' into a luminance lookup."""
    entries = colors.split()
    if not 2 <= len(entries) <= 32:
        raise ValueError("Choose 2–32 gradient colors, e.g. black purple white.")
    points = []
    for i, entry in enumerate(entries):
        name, _, pos = entry.rpartition(",")
        if not name:
            name = entry
            value = i / (len(entries) - 1)
        else:
            try:
                value = float(pos.rstrip("%")) / (100 if pos.endswith("%") else 1)
            except ValueError as exc:
                raise ValueError("Use gradient stops like red,0.5 or red,50%.") from exc
        if not 0 <= value <= 1 or (points and value <= points[-1][0]):
            raise ValueError("Gradient positions must increase from 0 to 1.")
        points.append((value, *_rgb(name)))
    positions, *channels = zip(*points)
    scale = np.linspace(0, 1, 256)
    table = np.stack([np.interp(scale, positions, c) for c in channels], axis=1)
    return (table[::-1] if reverse else table).round().astype(np.uint8)


def _cube(data: bytes) -> tuple[list[int] | None, ImageFilter.Color3DLUT | None]:
    """Parse a single 1D or 3D .cube table, never paths, expressions or external resources."""
    if not data or len(data) > MAX_CUBE_BYTES:
        raise ValueError("Use a .cube file up to 12 MiB.")
    minimum = np.zeros(3)
    maximum = np.ones(3)
    table = None
    dim = 0
    size = count = 0
    try:
        for index, line in enumerate(BytesIO(data), 1):
            if index > 350_000 or len(line) > 4096:
                raise ValueError
            parts = line.removeprefix(b"\xef\xbb\xbf").partition(b"#")[0].split()
            if not parts or parts[0] == b"TITLE":
                continue
            key = parts[0]
            if key in (b"LUT_1D_SIZE", b"LUT_3D_SIZE"):
                if table is not None or len(parts) != 2:
                    raise ValueError
                dim = 1 if key == b"LUT_1D_SIZE" else 3
                size = int(parts[1])
                if not 2 <= size <= (65536 if dim == 1 else 65):
                    raise ValueError
                table = np.empty((size**dim, 3), np.float32)
            elif key in (b"DOMAIN_MIN", b"DOMAIN_MAX"):
                if count or len(parts) != 4:
                    raise ValueError
                bounds = minimum if key == b"DOMAIN_MIN" else maximum
                bounds[:] = parts[1:]
            elif key in (b"LUT_3D_INPUT_RANGE", b"LUT_1D_INPUT_RANGE"):
                if count or len(parts) != 3:
                    raise ValueError
                minimum[:] = float(parts[1])
                maximum[:] = float(parts[2])
            else:
                if table is None or count >= len(table) or len(parts) != 3:
                    raise ValueError
                table[count] = parts
                count += 1
        if table is None or count != len(table) or not np.isfinite(table).all():
            raise ValueError
        if not np.all((minimum >= -65536) & (maximum <= 65536) & (minimum < maximum)):
            raise ValueError
    except (ValueError, OverflowError) as exc:
        raise ValueError(
            "Invalid .cube. Use one complete 1D table or a 3D table up to 65³."
        ) from exc
    np.clip(table, 0, 1, out=table)
    # Pillow's trilinear lookup uses the same red-fastest ordering as .cube.
    lookup = None
    if dim == 1 or minimum.any() or (maximum != 1).any():
        x = np.linspace(0, 1, 256)
        curves = []
        for i in range(3):
            y = (x - minimum[i]) / (maximum[i] - minimum[i])
            if dim == 1:
                y = np.interp(y, np.linspace(0, 1, size), table[:, i])
            curves.extend((255 * y.clip(0, 1)).round().astype(int).tolist())
        lookup = curves
    return lookup, ImageFilter.Color3DLUT(size, table) if dim == 3 else None


def _grade(rgb: Image.Image, options: dict[str, Any]) -> Image.Image:
    strength = options["strength"]
    if "lut_data" in options:
        if "_cube" not in options:
            data = options["lut_data"]
            if not isinstance(data, bytes):
                raise ValueError("Attach a .cube file.")
            options["_cube"] = _cube(data)
        lookup, table = options["_cube"]
        graded = rgb.point(lookup) if lookup is not None else rgb
        if table is not None:
            graded = graded.filter(table)
    elif options["preset"] == "mono":
        graded = rgb.convert("L").convert("RGB")
    else:
        shadows, lights, contrast = {
            "warm": ((0.04, 0.01, -0.05), (0.06, 0.02, -0.06), 1.01),
            "cool": ((-0.05, 0.01, 0.06), (-0.04, 0.02, 0.05), 1.01),
            "cinematic": ((-0.07, 0.06, 0.10), (0.10, 0.01, -0.12), 1.09),
            "faded": ((0.12, 0.09, 0.14), (-0.03, -0.06, -0.13), 1.0),
        }[options["preset"]]
        x = np.linspace(0, 1, 256)
        curves = np.stack(
            [
                (x - 0.5) * contrast + 0.5 + lo * (1 - x) + hi * x
                for lo, hi in zip(shadows, lights)
            ]
        )
        graded = rgb.point(
            (255 * curves.clip(0, 1)).round().astype(int).ravel().tolist()
        )
    return Image.blend(rgb, graded, strength)


def _rainbow(rgb: Image.Image, options: dict[str, Any]) -> Image.Image:
    hue = np.arange(256, dtype=np.uint8)
    strip = Image.merge(
        "HSV",
        (
            Image.fromarray(hue.reshape(1, 256)),
            Image.new("L", (256, 1), 220),
            Image.new("L", (256, 1), 255),
        ),
    ).convert("RGB")
    if options["vertical"]:
        strip = strip.transpose(Image.Transpose.ROTATE_270)
    return Image.blend(rgb, strip.resize(rgb.size), options["amount"])


def _recolor(rgb: Image.Image, amount: float) -> Image.Image:
    if not amount:
        return rgb
    hsv = np.asarray(cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2HSV), dtype=np.uint8)
    x = np.arange(256)
    # Boost low saturation more than already saturated pixels.
    hsv[:, :, 1] = np.rint(x + amount * 0.5 * x * (1 - x / 255)).astype(np.uint8)[
        hsv[:, :, 1]
    ]
    hsv[:, :, 2] = np.rint(x + amount * 0.3 * x * (1 - x / 255)).astype(np.uint8)[
        hsv[:, :, 2]
    ]
    return Image.fromarray(cv2.cvtColor(hsv, cv2.COLOR_HSV2RGB))


def _seed(options: dict[str, Any]) -> int:
    if options["seed"]:
        return options["seed"]
    if "_seed" not in options:
        options["_seed"] = int(np.random.SeedSequence().generate_state(1)[0])
    return options["_seed"]


def _swap_channels(frame: Image.Image, options: dict[str, Any]) -> Image.Image:
    from itertools import permutations

    rng = np.random.default_rng(_seed(options))
    channels = 4 if options["alpha"] else 3
    orders = np.array(list(permutations(range(channels)))[1:], np.uint8)
    result = np.array(frame)
    # Limit temporary index arrays on large images; each pixel gets its own order.
    for y in range(0, frame.height, 128):
        chunk = result[y : y + 128, :, :channels]
        choice = rng.integers(len(orders), size=chunk.shape[:2], dtype=np.uint8)
        chunk[:] = np.take_along_axis(chunk, orders[choice], axis=2)
    return Image.fromarray(result)


def _painted(rgb: Image.Image, effect: str, options: dict[str, Any]) -> Image.Image:
    # Edge-aware smoothing followed by either cel shading or directional relief.
    image = np.asarray(rgb)
    smooth = image if effect == "emboss" else cv2.bilateralFilter(image, 5, 50, 5)
    gray = cv2.cvtColor(smooth, cv2.COLOR_RGB2GRAY)
    if effect == "cartoon":
        steps = options["levels"] - 1
        quantized = np.round(np.arange(256) * steps / 255) * 255 / steps
        flat = cv2.LUT(smooth, quantized.round().astype(np.uint8))
        edges = cv2.adaptiveThreshold(
            gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 9, 4
        )
        return Image.fromarray(cv2.bitwise_and(flat, flat, mask=edges))
    kernel = (
        np.array([[-1, -1, 0], [-1, 0, 1], [0, 1, 1]], np.float32) * options["amount"]
    )
    texture = cv2.filter2D(gray, cv2.CV_8U, kernel, delta=128)
    if effect == "emboss":
        return Image.fromarray(texture).convert("RGB")
    return Image.fromarray(
        cv2.addWeighted(
            smooth, 1, cv2.cvtColor(texture, cv2.COLOR_GRAY2RGB), 0.65, -83.2
        )
    )


def _popart(frame: Image.Image) -> Image.Image:
    palettes = (
        ("#250038", "#ee1b76", "#ffe233"),
        ("#2c174a", "#31cdbb", "#f1ff95"),
        ("#301451", "#ff8530", "#ff8ac6"),
        ("#160c36", "#6069ed", "#52e5ff"),
    )
    # All panels use the same print. Reduce and quantize only once.
    tile = frame.resize(
        ((frame.width + 1) // 2, (frame.height + 1) // 2), Image.Resampling.BICUBIC
    )
    gray = ImageOps.posterize(ImageOps.autocontrast(tile.convert("L")), 3)
    alpha = tile.getchannel("A")
    output = Image.new("RGBA", frame.size)
    for i, (black, mid, white) in enumerate(palettes):
        row, col = divmod(i, 2)
        colored = ImageOps.colorize(gray, black, white, mid)
        colored.putalpha(alpha)
        output.paste(colored, (tile.width * col, tile.height * row))
    return output


def _tiles(frame: Image.Image, effect: str, options: dict[str, Any]) -> Image.Image:
    count = min(frame.width, frame.height, options["grid"])
    rng = np.random.default_rng(_seed(options))
    cells = [
        (
            x * frame.width // count,
            y * frame.height // count,
            (x + 1) * frame.width // count,
            (y + 1) * frame.height // count,
        )
        for y in range(count)
        for x in range(count)
    ]
    sources = cells.copy()
    if effect == "scramble":
        rng.shuffle(sources)
    rotations = (
        None,
        Image.Transpose.ROTATE_90,
        Image.Transpose.ROTATE_180,
        Image.Transpose.ROTATE_270,
    )
    output = Image.new("RGBA", frame.size)
    for target, source in zip(cells, sources):
        tile = frame.crop(source)
        if effect == "tiledice":
            rotation = rotations[int(rng.integers(4))]
            if rotation is not None:
                tile = tile.transpose(rotation)
        size = target[2] - target[0], target[3] - target[1]
        if tile.size != size:
            tile = tile.resize(size, Image.Resampling.BILINEAR)
        output.paste(tile, target[:2])
    return output


def _mitosis(frame: Image.Image, progress: float, vertical: bool) -> Image.Image:
    # Pull the cells apart while squeezing each copy along the split axis.
    if vertical:
        frame = frame.transpose(Image.Transpose.TRANSPOSE)
    w, h = frame.size
    spread = 0.5 - 0.5 * math.cos(math.pi * min(1.0, progress * 1.35))
    gap = round(w * 0.08 * math.sin(math.pi * spread))
    left = max(1, w - round((w - w // 2) * spread))
    right = max(1, w - round((w // 2) * spread))
    output = Image.new("RGBA", frame.size)
    output.paste(frame.resize((left, h), Image.Resampling.BILINEAR), (-gap, 0))
    output.paste(
        frame.resize((right, h), Image.Resampling.BILINEAR), (w - right + gap, 0)
    )
    return output.transpose(Image.Transpose.TRANSPOSE) if vertical else output


def _television(
    frame: Image.Image, progress: float, options: dict[str, Any]
) -> Image.Image:
    width, height = frame.size
    # Roll each scanline independently, with a drifting band of sync loss.
    rows = np.linspace(0, 1, height, endpoint=False, dtype=np.float32)
    distance = (rows - progress + 0.5) % 1 - 0.5
    noise = np.sin(rows * options["detail"] * 95 + progress * math.tau * 3)
    tear = np.exp(-np.square(distance * 13)) * (0.2 + 0.09 * noise)
    shift = np.rint((tear + 0.009 * noise) * width * options["amount"]).astype(np.int32)
    if not shift.any():
        return frame.copy()
    result = np.empty((height, width, 4), np.uint8)
    source = np.asarray(frame)
    columns = np.arange(width, dtype=np.int32)
    for y in range(0, height, 128):
        offsets = shift[y : y + 128, None]
        indices = (columns - offsets) % width
        result[y : y + 128] = source[np.arange(y, y + len(offsets))[:, None], indices]
    return Image.fromarray(result)


def _timecode(frame: Image.Image, options: dict[str, Any]) -> Image.Image:
    fps = options["fps"]
    seconds, subframe = divmod(int(float(options.get("_seconds", 0)) * fps + 1e-6), fps)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    stamp = f"{hours:02}:{minutes:02}:{seconds:02}:{subframe:02}"
    font = load_effect_font("Roboto", max(7, min(frame.width // 9, frame.height // 15)))
    left, top, right, bottom = font.getbbox(stamp)
    pad = max(2, (bottom - top) // 4)
    w = right - left + 2 * pad
    h = bottom - top + 2 * pad
    pos = options["position"]
    x = frame.width - pad - w if "right" in pos else pad
    y = frame.height - pad - h if "bottom" in pos else pad
    if pos == "center":
        x, y = (frame.width - w) // 2, (frame.height - h) // 2
    output = frame.copy()
    draw = ImageDraw.Draw(output)
    draw.rectangle((x, y, x + w - 1, y + h - 1), fill="black")
    draw.text((x + pad - left, y + pad - top), stamp, font=font, fill="white")
    return output


def _android(rgb: Image.Image, options: dict[str, Any]) -> Image.Image:
    width = min(options["width"], rgb.width)
    reduced = rgb.resize(
        (width, max(1, round(width * rgb.height / rgb.width))), Image.Resampling.BOX
    )
    with BytesIO() as data:
        reduced.save(data, "JPEG", quality=options["quality"], subsampling=2)
        data.seek(0)
        with Image.open(data) as blocks:
            return blocks.resize(rgb.size, Image.Resampling.NEAREST)


def _styled(rgb: Image.Image, effect: str, options: dict[str, Any]) -> Image.Image:
    amount = options["amount"]
    gray = np.asarray(rgb.convert("L"))
    if effect == "charcoal":
        blur = cv2.GaussianBlur(gray, (0, 0), sigmaX=3.0)
        paper = cv2.divide(gray, np.maximum(blur, 1), scale=255.0)
        sketch = cv2.subtract(
            paper, cv2.convertScaleAbs(cv2.Laplacian(gray, cv2.CV_16S))
        )
        return Image.blend(rgb, Image.fromarray(sketch).convert("RGB"), amount)
    if effect == "edgedetect":
        dx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
        dy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
        magnitude = cv2.convertScaleAbs(cv2.magnitude(dx, dy), alpha=amount)
        edges = Image.fromarray(magnitude).convert("RGB")
        return ImageChops.screen(rgb, edges) if options["overlay"] else edges
    raise ValueError(f"Unknown visual effect: {effect}")


def _bloom(
    rgb: Image.Image, alpha: Image.Image, radius: int, amount: float
) -> Image.Image:
    # Mask the glow source, not the underlying picture: transparent pixels
    # must not bleed onto visible areas or darken translucent edges.
    bright = ImageChops.multiply(rgb, rgb)
    if alpha.getextrema() != (255, 255):
        bright = Image.composite(bright, Image.new("RGB", rgb.size), alpha)
    step = max(1, radius // 4)
    if step > 1:
        bright = bright.reduce(step)
    blurred = bright.filter(ImageFilter.GaussianBlur(radius / step))
    if step > 1:
        blurred = blurred.resize(rgb.size, Image.Resampling.BILINEAR)
    return Image.blend(rgb, ImageChops.screen(rgb, blurred), amount)


def _color(
    rgb: Image.Image, effect: str, options: dict[str, Any], progress: float
) -> Image.Image:
    if effect == "lut":
        return _grade(rgb, options)
    if effect == "acid":
        if "_table" not in options:
            levels = options["levels"]
            table = np.random.default_rng(_seed(options)).random(
                (levels**3, 3), dtype=np.float32
            )
            options["_table"] = ImageFilter.Color3DLUT(levels, table)
        return Image.blend(rgb, rgb.filter(options["_table"]), options["amount"])
    if effect == "derain":
        return Image.merge("HSV", rgb.split()).convert("RGB")
    if effect == "rain":
        return _rainbow(rgb, options)
    if effect == "recolor":
        return _recolor(rgb, options["amount"])
    if effect == "solarize":
        return ImageOps.solarize(rgb, options["threshold"])
    if effect == "android":
        return _android(rgb, options)
    if effect == "flash":
        pulse = (1 - math.cos(math.tau * progress)) * 0.5
        return Image.blend(rgb, ImageOps.invert(rgb), pulse * options["amount"])
    if effect in {"artistic", "cartoon", "emboss"}:
        return _painted(rgb, effect, options)
    if effect in {"gradientmap", "vaporwave", "raingold"}:
        if "_gradient" not in options:
            colors = {
                "vaporwave": "#1d064c #ff48b3 #4df5fa #fff3ff",
                "raingold": "#311059 #395577 #f74855 #ffc631 #fff8cc",
            }.get(effect) or options["colors"]
            options["_gradient"] = _gradient(colors, options.get("reverse", False))
        indexed = rgb.convert("L")
        indexed.putpalette(options["_gradient"].tobytes())
        graded = indexed.convert("RGB")
        if effect == "vaporwave":
            scanlines = np.array(graded)
            scanlines[::3] -= scanlines[::3] // 5
            graded = Image.fromarray(scanlines)
        return Image.blend(rgb, graded, options.get("amount", 1.0))
    return _styled(rgb, effect, options)


def render(
    effect: str,
    frame: Image.Image,
    options: dict[str, Any],
    progress: float,
    second: Image.Image | None = None,
) -> Image.Image:
    """Render one frame; retain the options dictionary for the lifetime of a clip."""
    for key, value in SPECS[effect][1].items():
        options.setdefault(key, value)
    for key, (low, high) in RANGES.get(effect, {}).items():
        if not low <= options[key] <= high:
            raise ValueError(f"{key.title()} must be between {low} and {high}.")
    for key, choices in CHOICES.get(effect, {}).items():
        if options[key] not in choices:
            raise ValueError(f"Choose {key} from {', '.join(choices)}.")
    if frame.mode != "RGBA":
        frame = frame.convert("RGBA")
    if effect == "chromakey":
        return _chromakey(frame, options)
    if effect == "opacity":
        result = frame.copy()
        result.putalpha(
            frame.getchannel("A").point(
                [round(i * options["opacity"] / 100) for i in range(256)]
            )
        )
        return result
    if effect == "swapcolors":
        return _swap_channels(frame, options)
    if effect == "swaprgba":
        order = options["order"].lower()
        if len(order) == 3:
            order += "a"
        if sorted(order) != list("abgr"):
            raise ValueError("Use each RGBA channel exactly once, e.g. bgra.")
        return Image.merge("RGBA", [frame.getchannel(c.upper()) for c in order])
    if effect == "popart":
        return _popart(frame)
    if effect in {"scramble", "tiledice"}:
        return _tiles(frame, effect, options)
    if effect == "mitosis":
        return _mitosis(frame, progress, options["vertical"])
    if effect == "offset":
        x, y = options["x"], options["y"]
        background = options["background"].lower()
        if background == "wrap":
            return ImageChops.offset(frame, x, y)
        result = Image.new(
            "RGBA",
            frame.size,
            (0, 0, 0, 0) if background == "transparent" else _rgb(background),
        )
        result.paste(frame, (x, y))
        return result
    if effect == "timecode":
        return _timecode(frame, options)
    if effect == "tvsimulator":
        return _television(frame, progress, options)
    rgb = frame.convert("RGB")
    alpha = frame.getchannel("A")
    if effect == "glow":
        result = _bloom(rgb, alpha, options["radius"], options["amount"])
    else:
        result = _color(rgb, effect, options, progress)
    result.putalpha(alpha)
    return result
