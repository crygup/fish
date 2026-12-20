"""Local text generators and media templates. All artwork is drawn at render time."""

from __future__ import annotations

import math
import random
from typing import Any, cast

import numpy as np
from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageOps

from utils.rich_text import text_font, wrap_inline_text

from .fonts import font_names, load_effect_font

Options = dict[str, Any]
Box = tuple[int, int, int, int]

SPECS: dict[str, tuple[str, Options]] = {
    "bsod": (
        "Create a blue screen with a custom error.",
        {"text": "Something went wrong."},
    ),
    "winerror": (
        "Create a desktop error dialog.",
        {
            "text": "An unexpected error occurred.",
            "title": "Error",
            "button": "OK",
            "icon": "error",
        },
    ),
    "neon": ("Light up a neon sign.", {"text": "Open", "color": "#ff529d"}),
    "retro": ("Write a chrome title over a sunset grid.", {"text": "Retro"}),
    "foggy": ("Write on a fogged-up window.", {"text": "Hello"}),
    "snow": ("Write a message in snow.", {"text": "Let it snow"}),
    "soup": ("Spell a message in alphabet soup.", {"text": "Soup"}),
    "rip": ("Engrave a tombstone.", {"text": "Gone fishing"}),
    "woodensign": ("Write on a wooden sign.", {"text": "Gone fishing"}),
    "treecarving": ("Carve a message into bark.", {"text": "Hello"}),
    "hacker": ("Display a terminal message.", {"text": "Access granted"}),
    "presidential": ("Create an emergency alert.", {"text": "This is a test."}),
    "textrender": (
        "Render styled text on a transparent or colored background.",
        {
            "text": "Hello",
            "font": "Roboto",
            "size": 64,
            "color": "white",
            "outline": "black",
            "stroke": 2,
            "background": "transparent",
            "bold": False,
        },
    ),
    "demotivate": (
        "Frame media as a demotivational poster.",
        {"text": "Motivation", "subtitle": ""},
    ),
    "news": (
        "Add a breaking news banner and ticker.",
        {"text": "Breaking news", "ticker": "More on this story as it develops"},
    ),
    "notification": (
        "Add a phone notification.",
        {"text": "New message", "title": "Messages"},
    ),
    "snapchat": ("Add a translucent caption bar.", {"text": "Hello"}),
    "subtitle": ("Add movie-style subtitles.", {"text": "[music playing]"}),
    "tiktok": (
        "Draw a caption with rounded text boxes.",
        {"text": "Hello", "color": "white"},
    ),
    "youtube": (
        "Create a video watch page.",
        {"text": "New video", "channel": "Fishie"},
    ),
    "pat": ("Pat the supplied image or avatar.", {}),
    "speechbubble": (
        "Cut out a speech bubble or fill it white.",
        {"direction": "left", "white": False},
    ),
    "achievement": ("Show an achievement popup.", {"text": "Achievement unlocked"}),
    "triggered": ("Shake the image with a reaction banner.", {"text": "Triggered"}),
    "instantcamera": ("Frame media as an instant photo.", {"text": ""}),
    "glass": ("Add a shattered glass effect.", {}),
    "burn": ("Animate a burning photo.", {}),
    "bill": ("Engrave an image on a banknote.", {}),
    "latte": ("Turn an image into latte art.", {}),
    "museum": ("Hang media in a gallery frame.", {}),
    "oldtv": ("Play media on a vintage television.", {}),
    "paper": ("Print media on textured paper.", {}),
    "universe": ("Blend media into a star field.", {}),
    "timesquare": ("Put media on a city billboard.", {}),
    "wasted": ("Show a monochrome game-over screen.", {"text": "Wasted"}),
    "notresponding": ("Freeze media in a desktop window.", {"text": "Application"}),
    "bandicam": ("Add a Bandicam-style watermark.", {"text": "www.BANDICAM.com"}),
    "hypercam": (
        "Add a HyperCam-style watermark.",
        {"text": "Unregistered HyperCam 2"},
    ),
    "binoculars": ("View media through binoculars.", {}),
    "flies": ("Animate a swarm of flies.", {"count": 9}),
    "stock": ("Add a tiled stock watermark.", {"text": "stock", "opacity": 35}),
    "rtx": ("Compare two images side by side or simulate an upgrade.", {}),
}
RANGES: dict[str, dict[str, tuple[int, int]]] = {
    "textrender": {"size": (8, 160), "stroke": (0, 12)},
    "flies": {"count": (1, 32)},
    "stock": {"opacity": (5, 100)},
}
CHOICES = {
    "speechbubble": {"direction": ("left", "center", "right")},
    "winerror": {"icon": ("error", "warning", "info", "question")},
    "textrender": {"font": font_names()},
}
GENERATORS = {
    "bsod",
    "winerror",
    "neon",
    "retro",
    "foggy",
    "snow",
    "soup",
    "rip",
    "woodensign",
    "treecarving",
    "hacker",
    "presidential",
    "textrender",
}
ANIMATED = {"pat", "triggered", "burn", "flies"}


def _color(name: str) -> tuple[int, int, int, int]:
    if name.casefold() in {"none", "transparent"}:
        return 0, 0, 0, 0
    try:
        return cast(tuple[int, int, int, int], ImageColor.getcolor(name, "RGBA"))
    except ValueError as exc:
        raise ValueError("Use a color name or hex value.") from exc


def _label(
    image: Image.Image,
    text: str,
    rect: Box,
    size: int,
    color: str | tuple[int, ...] = "white",
    *,
    family: str = "",
    mono: bool = False,
    left: bool = False,
    stroke: int = 0,
    outline: str = "black",
    single: bool = False,
    boxes: str = "",
) -> None:
    """Wrap the text at the requested point size, then shrink to fit the box."""
    if not text.strip():
        return
    x, y, r, b = rect
    width, height = max(1, r - x), max(1, b - y)
    draw = ImageDraw.Draw(image)
    if single:
        text = " ".join(text.split())
    size = max(1, size)
    while True:
        font = (
            load_effect_font(family, size, bold=True)
            if family and text.isascii()
            else text_font(text, size, mono=mono)
        )
        lines = (
            [text]
            if single
            else [
                "".join(token.value for token in line)
                for paragraph in text.splitlines()
                for line in wrap_inline_text(
                    paragraph or " ", font, size, {}, max(1, width - 2 * stroke)
                )
            ]
        )
        bounds = [
            draw.textbbox((0, 0), line, font=font, stroke_width=stroke)
            for line in lines
        ]
        line_height = max(1, max(bb[3] - bb[1] for bb in bounds))
        gap = round(size * (0.33 if boxes else 0.22))
        block_height = len(lines) * line_height + (len(lines) - 1) * gap
        scale = min(
            width / max(1, max(bb[2] - bb[0] for bb in bounds)), height / block_height
        )
        if scale >= 1 or size == 1:
            break
        size = max(1, int(size * max(0.6, scale)))
    y += (height - block_height) // 2
    for line, (x0, y0, x1, y1) in zip(lines, bounds):
        line_width = x1 - x0
        start = x if left else x + (width - line_width) // 2
        if boxes:
            pad = max(1, size // 6)
            draw.rounded_rectangle(
                (
                    start - 2 * pad,
                    y - pad,
                    start + line_width + 2 * pad,
                    y + line_height + pad,
                ),
                radius=pad,
                fill=_color(boxes),
            )
        draw.text(
            (start - x0, y - y0 + (line_height - y1 + y0) // 2),
            line,
            font=font,
            fill=color,
            stroke_width=stroke,
            stroke_fill=outline,
        )
        y += line_height + gap


def _standalone(o: Options) -> Image.Image:
    text = o["text"]
    font = load_effect_font(o["font"], o["size"], bold=o["bold"])
    stroke = o["stroke"]
    lines = [
        "".join(token.value for token in line)
        for part in text.splitlines()
        for line in wrap_inline_text(part or " ", font, o["size"], {}, 1440)
    ]
    content = "\n".join(lines)
    style = {
        "font": font,
        "stroke_width": stroke,
        "align": "center",
        "spacing": max(4, o["size"] // 6),
    }
    draw = ImageDraw.Draw(Image.new("L", (1, 1)))
    x, y, r, b = draw.multiline_textbbox((0, 0), content, **style)
    if b - y > 1800 or r - x > 1800:
        raise ValueError(
            "That text is too large. Try a smaller size or a shorter message."
        )
    canvas = Image.new(
        "RGBA", (round(r - x) + 8, round(b - y) + 8), _color(o["background"])
    )
    ImageDraw.Draw(canvas).multiline_text(
        (4 - x, 4 - y),
        content,
        fill=_color(o["color"]),
        stroke_fill=_color(o["outline"]),
        **style,
    )
    return canvas


def _gradient(size: tuple[int, int], top: str, bottom: str) -> Image.Image:
    return ImageOps.colorize(
        Image.linear_gradient("L").resize(size), top, bottom
    ).convert("RGBA")


def _texture(
    size: tuple[int, int], low: str, high: str, scale: tuple[int, int] | None = None
) -> Image.Image:
    """Regenerate the same paper, grain or bark every frame (no random flicker)."""
    w, h = scale or size
    noise = np.random.default_rng(42).integers(0, 256, (h, w), dtype=np.uint8)
    pattern = Image.fromarray(noise).resize(size, Image.Resampling.BICUBIC)
    return ImageOps.colorize(pattern, low, high).convert("RGBA")


def _dialog(effect: str, o: Options) -> Image.Image:
    text = o["text"]
    if effect == "bsod":
        im = Image.new("RGBA", (880, 480), "#0079d5")
        _label(im, ":(", (74, 38, 800, 150), 110, left=True)
        _label(im, text, (74, 180, 780, 316), 34, left=True)
        _label(im, "0% complete", (74, 340, 780, 390), 29, left=True)
        _label(
            im,
            "Stop code: UNEXPECTED_ERROR",
            (74, 414, 780, 446),
            17,
            mono=True,
            left=True,
        )
    elif effect == "winerror":
        im = Image.new("RGBA", (580, 226), "#d5d5d5")
        d = ImageDraw.Draw(im)
        d.rectangle((3, 3, 576, 222), outline="#505050", width=2)
        d.rectangle((7, 7, 572, 43), fill="#001875")
        _label(im, o["title"], (16, 12, 522, 39), 21, left=True, single=True)
        d.rectangle((540, 12, 565, 37), fill="#cccccc", outline="white")
        d.line((546, 18, 559, 31), fill="black", width=3)
        d.line((559, 18, 546, 31), fill="black", width=3)
        icon, color = {
            "error": ("×", "#cb261a"),
            "warning": ("!", "#c37a12"),
            "question": ("?", "#1f6499"),
            "info": ("i", "#1958ba"),
        }[o["icon"]]
        d.ellipse((26, 78, 82, 134), fill=color)
        _label(im, icon, (28, 80, 80, 132), 44)
        _label(im, text, (100, 56, 552, 157), 22, "black", left=True)
        d.rectangle((217, 166, 363, 204), fill="#ccc", outline="black", width=2)
        d.rectangle((223, 171, 357, 199), outline="#606060")
        _label(im, o["button"], (227, 173, 353, 197), 18, "black", single=True)
    elif effect == "presidential":
        im = Image.new("RGBA", (660, 286))
        d = ImageDraw.Draw(im)
        d.rounded_rectangle((0, 0, 659, 285), radius=32, fill="#e8e8ed")
        d.line((1, 218, 658, 218), fill="#afb0b4", width=2)
        _label(im, "Emergency Alert", (24, 18, 636, 61), 31, "black")
        _label(im, text, (32, 74, 628, 202), 27, "#232328")
        _label(im, "Dismiss", (30, 228, 630, 272), 25, "#0075ff")
    else:
        im = Image.new("RGBA", (768, 424), "#02130c")
        d = ImageDraw.Draw(im)
        for i, col in enumerate(["#ff6258", "#ffbe42", "#34cd67"]):
            d.ellipse((18 + 25 * i, 15, 34 + 25 * i, 31), fill=col)
        _label(
            im,
            "> connecting ...\n> decrypting ...   [################] 100%",
            (30, 58, 738, 142),
            24,
            "#57be77",
            mono=True,
            left=True,
        )
        _label(
            im, text + " _", (30, 158, 738, 377), 42, "#93ff7a", mono=True, left=True
        )
        for y in range(3, 424, 4):
            d.line((0, y, 768, y), fill="#0b301c")
    return im


def _title(effect: str, o: Options) -> Image.Image:
    text = o["text"]
    if effect == "neon":
        base = _texture((800, 384), "#100b26", "#1b1738")
        d = ImageDraw.Draw(base)
        for i in range(0, 384, 48):
            d.line((0, i, 800, i), fill="#0b081b", width=3)
            for x in range(i % 96 // 48 * 70, 800, 140):
                d.line((x, i, x, i + 48), fill="#0b081b", width=3)
        mask = Image.new("RGBA", base.size)
        _label(mask, text, (60, 50, 740, 334), 155, family="Pacifico")
        alpha = mask.getchannel("A")
        paint = Image.new("RGBA", base.size, _color(o["color"]))
        for radius in (32, 10, 3):
            base.paste(paint, (0, 0), alpha.filter(ImageFilter.GaussianBlur(radius)))
        base.alpha_composite(mask)
        return base
    canvas = _gradient((800, 448), "#090822", "#931d99")
    d = ImageDraw.Draw(canvas)
    rng = random.Random(938)
    for _ in range(260):
        x, y = rng.randrange(800), rng.randrange(280)
        d.line((x, y, x + 1, y + 1), fill="#dab0ff")
    sun = Image.new("L", canvas.size)
    sd = ImageDraw.Draw(sun)
    sd.ellipse((262, 18, 538, 294), fill=255)
    for y in range(120, 282, 16):
        sd.line((260, y, 540, y), fill=0, width=(y - 80) // 22)
    canvas.paste(_gradient(canvas.size, "#ffdf89", "#ef116a"), (0, 0), sun)
    d.rectangle((0, 282, 799, 447), fill="#130e42")
    for x in range(-1500, 2400, 154):
        d.line((400, 240, x, 500), fill="#7a43c6", width=2)
    for j in range(13):
        y = 282 + j * j
        d.line((0, y, 800, y), fill="#c334da", width=2)
    letters = Image.new("RGBA", canvas.size)
    _label(
        letters,
        text.upper(),
        (28, 92, 772, 310),
        165,
        family="Bangers",
        stroke=4,
        outline="#32164e",
    )
    shadow = ImageOps.colorize(letters.getchannel("A"), "black", "#fd247f")
    canvas.paste(shadow, (6, 6), letters.getchannel("A"))
    canvas.alpha_composite(letters)
    chrome = _gradient(canvas.size, "#2669ff", "#f9f5ff")
    chrome.paste(_gradient((800, 247), "#6428ae", "#ff6fda"), (0, 201))
    canvas.paste(chrome, (0, 0), letters.getchannel("R"))
    return canvas


def _carving(effect: str, text: str) -> Image.Image:
    if effect == "soup":
        im = _texture((620, 620), "#875237", "#cb8d50", (12, 360))
        d = ImageDraw.Draw(im)
        d.ellipse((24, 32, 604, 612), fill="#64351f")
        d.ellipse((20, 20, 600, 600), fill="white", outline="#d8c6b7", width=9)
        d.ellipse((61, 61, 559, 559), fill="#ca3c17", outline="#ac2c0a", width=7)
        rng = random.Random(791)
        for _ in range(510):
            x, y = rng.randint(71, 549), rng.randint(71, 549)
            if (x - 310) ** 2 + (y - 310) ** 2 < 233**2:
                d.ellipse(
                    (x, y, x + 6, y + 5),
                    fill=rng.choice(("#ba3c13", "#ed601e", "#9f4318", "#cd3415")),
                )
        for i, char in enumerate("MRKBLQHEADJSNWF"):
            t = math.tau * i / 15
            x = round(310 + 202 * math.cos(t))
            y = round(310 + 202 * math.sin(t))
            _label(im, char, (x - 24, y - 25, x + 24, y + 25), 39, "#ffcd72")
        bounds = (150, 205, 470, 415)
        dark, light = "#8e2c0e", "#ffe3a2"
        text = text.upper()
    elif effect == "rip":
        im = _gradient((540, 484), "#100a29", "#bc7699")
        d = ImageDraw.Draw(im)
        d.ellipse((386, 25, 507, 146), fill="#f7e5da")
        d.ellipse((404, 18, 522, 131), fill="#2c1a42")
        d.rectangle((0, 390, 540, 484), fill="#202530")
        stone = Image.new("L", im.size)
        ImageDraw.Draw(stone).rounded_rectangle(
            (84, 38, 456, 625), radius=182, fill=255
        )
        im.paste(_texture(im.size, "#777583", "#a09faa"), (0, 0), stone)
        d.rectangle((64, 395, 476, 425), fill="#605d69")
        d.rectangle((45, 425, 495, 447), fill="#4f4c56")
        _label(
            im, "R.I.P.", (138, 80, 402, 185), 80, "#313138", family="Playfair Display"
        )
        bounds = (112, 194, 428, 352)
        dark, light = "#ccc9ce", "#323036"
    else:
        size = (800, 400)
        bounds = (65, 50, 735, 350)
        if effect == "snow":
            im = _texture(size, "#c9deed", "#f5ffff")
            dark, light = "#fbffff", "#799dbc"
        elif effect == "foggy":
            im = _gradient(size, "#455474", "#aeccd2")
            d = ImageDraw.Draw(im)
            rng = random.Random(880)
            for _ in range(230):
                x, y = rng.randrange(800), rng.randrange(400)
                d.ellipse((x, y, x + 6, y + 8), fill="#cedbe6", outline="#99aecc")
            im = im.filter(ImageFilter.GaussianBlur(2))
            dark, light = "#b5cada", "#233b51"
        elif effect == "treecarving":
            im = _texture(size, "#4f2d22", "#b47c51", (145, 12))
            dark, light = "#2e2018", "#ffd39b"
        else:
            im = _texture(size, "#975b30", "#edb979", (9, 248))
            d = ImageDraw.Draw(im)
            d.rectangle((12, 12, 787, 387), outline="#4d2819", width=7)
            for x in (38, 762):
                for y in (38, 362):
                    d.ellipse(
                        (x - 8, y - 8, x + 8, y + 8), fill="#4d392f", outline="#efd1ad"
                    )
            dark, light = "#f0c283", "#522514"
    family = "Lobster" if effect in {"foggy", "snow", "treecarving"} else "Anton"
    x, y, r, b = bounds
    _label(im, text, (x + 3, y + 4, r + 3, b + 4), 112, dark, family=family)
    _label(im, text, bounds, 112, light, family=family)
    return im


def _banner(effect: str, im: Image.Image, o: Options) -> Image.Image:
    text = o["text"]
    w, h = im.size
    unit = min(w, h)
    layer = Image.new("RGBA", im.size)
    d = ImageDraw.Draw(layer)
    pad = unit // 32
    if effect == "snapchat":
        y = h * 3 // 5
        d.rectangle((0, y - unit // 12, w, y + unit // 12), fill=(0, 0, 0, 155))
        _label(layer, text, (pad, y - unit // 16, w - pad, y + unit // 16), unit // 15)
    elif effect == "news":
        y = h - unit // 4
        d.rectangle((0, y, w, h), fill="#f7f8fb")
        d.rectangle((0, y - 3 * pad, unit // 3, y), fill="#cd2237")
        d.rectangle((0, h - 3 * pad, w, h), fill="#191e38")
        _label(
            layer, "LIVE", (pad, y - 3 * pad, unit // 3 - pad, y), unit // 14, left=True
        )
        _label(
            layer,
            text,
            (pad, y + pad // 2, w - pad, h - 3 * pad - pad // 2),
            unit // 11,
            "#151831",
            left=True,
        )
        _label(
            layer,
            o["ticker"],
            (pad, h - 3 * pad, w - pad, h),
            unit // 20,
            left=True,
            single=True,
        )
    elif effect == "notification":
        d.rounded_rectangle(
            (pad, pad, w - pad, 9 * pad), radius=2 * pad, fill=(245, 245, 251, 238)
        )
        d.rounded_rectangle(
            (2 * pad, 3 * pad, 6 * pad, 7 * pad), radius=pad, fill="#2bc765"
        )
        d.ellipse((2.5 * pad, 4 * pad, 5.5 * pad, 6 * pad), fill="white")
        d.polygon(
            [(3 * pad, 5 * pad), (3 * pad, 6.5 * pad), (4 * pad, 5 * pad)], fill="white"
        )
        _label(
            layer,
            o["title"],
            (7 * pad, 2 * pad, w - 7 * pad, 4 * pad),
            unit // 21,
            "#161616",
            left=True,
            single=True,
        )
        _label(
            layer,
            "now",
            (w - 6 * pad, 2 * pad, w - 2 * pad, 4 * pad),
            unit // 23,
            "#707070",
        )
        _label(
            layer,
            text,
            (7 * pad, 4 * pad, w - 2 * pad, 8 * pad),
            unit // 19,
            "#323232",
            family="Roboto",
            left=True,
        )
    elif effect == "achievement":
        x = (w - unit) // 2 + pad
        d.rounded_rectangle(
            (x, pad, w - x, 7 * pad), radius=3 * pad, fill=(30, 36, 32, 243)
        )
        d.ellipse((x + pad, 2 * pad, x + 5 * pad, 6 * pad), fill="#209e39")
        _label(layer, "★", (x + pad, 2 * pad, x + 5 * pad, 6 * pad), 3 * pad)
        _label(
            layer,
            "ACHIEVEMENT",
            (x + 6 * pad, 2 * pad, w - x - 2 * pad, 4 * pad),
            unit // 24,
            "#87ed98",
            left=True,
        )
        _label(
            layer,
            text,
            (x + 6 * pad, 4 * pad, w - x - 2 * pad, 6 * pad),
            unit // 17,
            left=True,
            single=True,
        )
    elif effect == "tiktok":
        backdrop = o["color"]
        r, g, b, _ = _color(backdrop)
        fill = "black" if r * 299 + g * 587 + b * 114 > 155000 else "white"
        _label(
            layer,
            text,
            (2 * pad, h // 5, w - 2 * pad, h // 2),
            unit // 12,
            fill,
            boxes=backdrop,
        )
    elif effect == "subtitle":
        _label(
            layer,
            text,
            (pad, h - unit // 4, w - pad, h - pad),
            unit // 15,
            "#ffde54",
            stroke=max(1, unit // 240),
        )
    elif effect == "wasted":
        im = ImageOps.grayscale(im).convert("RGBA")
        d.rectangle((0, h // 2 - unit // 8, w, h // 2 + unit // 8), fill=(0, 0, 0, 148))
        _label(
            layer,
            text.lower(),
            (pad, h // 2 - unit // 9, w - pad, h // 2 + unit // 9),
            unit // 4,
            "#dc343b",
            family="Anton",
            stroke=max(1, pad // 4),
        )
    elif effect == "bandicam":
        _label(
            layer,
            text,
            (pad, 1, w - pad, 2 * pad),
            unit // 22,
            stroke=max(1, pad // 9),
            single=True,
        )
    elif effect == "hypercam":
        _label(
            layer,
            text,
            (3, 1, w - 3, 2 * pad),
            unit // 22,
            "black",
            mono=True,
            left=True,
            boxes="white",
            single=True,
        )
    elif effect == "stock":
        tile = Image.new("RGBA", (unit * 2 // 5, unit // 5))
        _label(
            tile, text, (pad, 0, tile.width - pad, tile.height), unit // 15, single=True
        )
        tile = tile.rotate(22, resample=Image.Resampling.BICUBIC)
        for y in range(0, h, tile.height):
            for x in range(0, w, tile.width):
                layer.alpha_composite(tile, (x, y))
        layer.putalpha(
            layer.getchannel("A").point([v * o["opacity"] // 100 for v in range(256)])
        )
    return Image.alpha_composite(im, layer)


def _framing(effect: str, im: Image.Image, o: Options) -> Image.Image:
    w, h = im.size
    unit = min(w, h)
    p = unit // 16
    if effect == "demotivate":
        r, b = w + 4 * p, h + 8 * p
        out = Image.new("RGBA", (r, b), "black")
        d = ImageDraw.Draw(out)
        d.rectangle(
            (2 * p - 5, 2 * p - 5, w + 2 * p + 4, h + 2 * p + 4),
            outline="white",
            width=2,
        )
        out.alpha_composite(im, (2 * p, 2 * p))
        _label(
            out,
            o["text"].upper(),
            (p, b - 5 * p, r - p, b - 2 * p),
            3 * p,
            family="Playfair Display",
            single=True,
        )
        _label(out, o["subtitle"], (p, b - 2 * p, r - p, b - p // 2), p)
    elif effect == "youtube":
        out = Image.new("RGBA", (w, h + 5 * p), "#0e0e0e")
        out.alpha_composite(im)
        d = ImageDraw.Draw(out)
        d.rectangle((0, h - 3, w, h), fill="#424242")
        d.rectangle((0, h - 3, w * 3 // 5, h), fill="#ff2345")
        _label(
            out,
            o["text"],
            (p // 2, h + p // 3, w - p // 2, h + 2 * p),
            3 * p // 2,
            left=True,
            single=True,
        )
        d.ellipse((p // 2, h + 5 * p // 2, 5 * p // 2, h + 9 * p // 2), fill="#7847d4")
        d.polygon(
            ((p + 2, h + 3 * p), (p + 2, h + 4 * p), (2 * p, h + 7 * p // 2)),
            fill="white",
        )
        _label(
            out,
            o["channel"],
            (3 * p, h + 5 * p // 2, w - p // 2, h + 9 * p // 2),
            p,
            "#dedede",
            left=True,
            single=True,
        )
    elif effect == "notresponding":
        out = Image.new("RGBA", (w + 8, h + 2 * p + 4), "#e4e6ec")
        _label(
            out,
            o["text"] + " (Not Responding)",
            (8, 0, w - 2 * p, 2 * p),
            p,
            "#202024",
            left=True,
            single=True,
        )
        _label(out, "×", (w - 2 * p, 0, w, 2 * p), 2 * p, "#303039")
        out.alpha_composite(
            Image.blend(im, Image.new("RGBA", im.size, "white"), 0.48), (4, 2 * p)
        )
    elif effect == "oldtv":
        out = _texture((w + 7 * p, h + 2 * p), "#463124", "#7c5341", (4, h))
        d = ImageDraw.Draw(out)
        d.rounded_rectangle(
            (p // 2, p // 2, w + 3 * p // 2, h + 3 * p // 2),
            radius=2 * p,
            fill="#1a1715",
        )
        screen = ImageOps.colorize(
            ImageOps.grayscale(im), "#081317", "#ffffdf"
        ).convert("RGBA")
        mask = Image.new("L", im.size)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, w - 1, h - 1), radius=2 * p, fill=255
        )
        out.paste(screen, (p, p), mask)
        for y in range(2 * p, 8 * p, 3 * p):
            d.ellipse(
                (w + 3 * p, y, w + 5 * p, y + 2 * p),
                fill="#454240",
                outline="#d7cdaf",
                width=3,
            )
            d.line(
                (w + 4 * p, y + p, w + 4 * p + p // 2, y + p // 3),
                fill="white",
                width=2,
            )
        for y in range(9 * p, h + p, max(2, p // 3)):
            d.rectangle((w + 3 * p, y, w + 5 * p, y + 1), fill="#180c08")
    elif effect == "museum":
        out = _gradient((w + 6 * p, h + 6 * p), "#502836", "#341724")
        d = ImageDraw.Draw(out)
        for gap, color in enumerate(
            ("#55300f", "#f3c954", "#985817", "#e6a438", "#fff0c1", "#71431d")
        ):
            pad = p + gap * p // 3
            d.rectangle((pad, pad, out.width - pad, out.height - pad), fill=color)
        out.alpha_composite(im, (3 * p, 3 * p))
    else:
        photo = effect == "instantcamera"
        out = _texture((w + 2 * p, h + (5 if photo else 2) * p), "#eee8dc", "#fffcf4")
        if photo:
            out.alpha_composite(im, (p, p))
            _label(
                out,
                o["text"],
                (p, h + 2 * p, w + p, h + 4 * p),
                2 * p,
                "#242125",
                family="Lobster",
                single=True,
            )
        else:
            surface = out.crop((p, p, p + w, p + h))
            out.paste(ImageChops.multiply(surface, im), (p, p), im)
    return out


def _motion(effect: str, im: Image.Image, o: Options, progress: float) -> Image.Image:
    phase = progress * math.tau
    w, h = im.size
    unit = min(w, h)
    if effect == "pat":
        # The hand and the top of the image descend together; the base stays planted.
        im = ImageOps.fit(im, (400, 400))
        out = Image.new("RGBA", (512, 512))
        amount = (1 - math.cos(phase)) * 0.5
        width, height = 390 + int(70 * amount), 390 - int(83 * amount)
        out.alpha_composite(
            im.resize((width, height), Image.Resampling.LANCZOS),
            ((512 - width) // 2, 505 - height),
        )
        hand = Image.new("RGBA", (480, 166))
        d = ImageDraw.Draw(hand)
        for n in range(2):
            color = "#4d2922" if n == 0 else "#ffd1a7"
            border = 5 * n
            d.rounded_rectangle(
                (94 + border, 22 + border, 415, 135 - border), radius=52, fill=color
            )
            for x, y in [(80, 15), (49, 39), (23, 63), (35, 88)]:
                d.rounded_rectangle(
                    (x + border, y + border, 202, y + 41 - border),
                    radius=18,
                    fill=color,
                )
        d.rounded_rectangle(
            (136, 85, 282, 142), radius=26, fill="#ffd1a7", outline="#4d2922", width=5
        )
        d.rounded_rectangle(
            (327, 10, 470, 149), radius=18, fill="#8d75d6", outline="#4d2922", width=5
        )
        out.alpha_composite(hand, (133, 391 - height))
        return out
    if effect == "triggered":
        x = round(unit * 0.035 * math.sin(phase * 5))
        y = round(unit * 0.035 * math.cos(phase * 7))
        out = ImageChops.offset(im, x, y)
        out = Image.blend(out, Image.new("RGBA", im.size, "#ff3800"), 0.21)
        bar = unit // 5 + y // 2
        ImageDraw.Draw(out).rectangle((0, h - bar, w, h), fill="#f7a359")
        _label(
            out,
            o["text"].upper(),
            (unit // 20 + x, h - bar, w - unit // 20 + x, h),
            bar,
            "#392116",
            family="Anton",
            single=True,
        )
        return out
    if effect == "flies":
        out = im.copy()
        layer = Image.new("RGBA", im.size)
        d = ImageDraw.Draw(layer)
        size = unit // 56
        rng = random.Random(44)
        for i in range(o["count"]):
            t = phase + rng.random() * math.tau
            x = w * (0.5 + 0.45 * math.cos(t * (1 + i % 3)))
            y = h * (0.5 + 0.39 * math.sin(t * (2 + i % 4)))
            for side in (-1, 1):
                wing_x = x + side * size * 1.1
                wing_y = y - size * (1 + 0.5 * math.sin(t * 7))
                d.ellipse(
                    (wing_x - size, wing_y - size, wing_x + size, wing_y + size),
                    fill="#d1eff899",
                    outline="#2a353d",
                )
            d.ellipse((x - size, y - size, x + size, y + size * 1.5), fill="#121115")
        out.alpha_composite(layer)
        return out
    # Draw a moving sine front with a bright, scorched edge.
    coords = np.linspace(0, math.tau, w, dtype=np.float32)
    front = (0.9 - progress) * h + 0.045 * h * (
        np.cos(8 * coords + phase) + np.sin(5 * coords + phase)
    )
    distance = front[None, :] - np.arange(h, dtype=np.float32)[:, None]
    pixels = np.array(im)
    pixels[distance < unit * 0.05] = (67, 30, 17, 255)
    pixels[distance < unit * 0.025] = (246, 69, 4, 255)
    pixels[distance < unit * 0.009] = (255, 218, 74, 255)
    pixels[distance < 0] = (0, 0, 0, 0)
    return Image.fromarray(pixels)


def _mask(effect: str, im: Image.Image, o: Options) -> Image.Image:
    w, h = im.size
    u = min(w, h)
    mask = Image.new("L", im.size)
    d = ImageDraw.Draw(mask)
    if effect == "speechbubble":
        tip = int(w * {"left": 0.20, "center": 0.50, "right": 0.80}[o["direction"]])
        d.ellipse((-w // 5, -u // 3, w * 6 // 5, u // 6), fill=255)
        d.polygon(
            [(tip - u // 15, u // 9), (tip + u // 16, u // 9), (tip, u // 3)], fill=255
        )
        out = im.copy()
        out.paste("white" if o["white"] else (0, 0, 0, 0), mask=mask)
    else:
        radius = min(w // 3, h // 2 - 1)
        for x in (w // 2 - radius // 2, w // 2 + radius // 2):
            d.ellipse(
                (x - radius, h // 2 - radius, x + radius, h // 2 + radius), fill=255
            )
        out = Image.new("RGBA", im.size, "black")
        out.paste(im, mask=mask.filter(ImageFilter.GaussianBlur(radius / 35)))
    return out


def _scene(effect: str, im: Image.Image) -> Image.Image:
    if effect == "bill":
        out = _texture((880, 396), "#d9dac3", "#ffffed")
        d = ImageDraw.Draw(out)
        ink = "#315046"
        for x in (12, 18, 28, 33):
            d.rectangle((x, x, 879 - x, 395 - x), outline=ink, width=2)
        for i in range(33):
            d.ellipse((84 + i * 3, 98 - i, 792 - i * 3, 300 + i), outline="#689078")
        for x in [46, 705]:
            for y in [52, 275]:
                _label(
                    out,
                    "100",
                    (x, y, x + 129, y + 67),
                    61,
                    ink,
                    family="Playfair Display",
                )
        _label(out, "BANK OF FISHIE", (280, 42, 600, 76), 27, ink)
        _label(out, "ONE HUNDRED", (280, 310, 600, 349), 27, ink)
        box = (282, 82, 598, 306)
        portrait = ImageOps.fit(ImageOps.grayscale(im), (316, 224))
        portrait = ImageOps.posterize(portrait, 4)
        head = ImageOps.colorize(portrait, ink, "#fcfff0")
        for y in range(0, 224, 4):
            ImageDraw.Draw(head).line((0, y, 316, y), fill="#819683")
        shape = Image.new("L", head.size)
        ImageDraw.Draw(shape).ellipse((0, 0, 315, 223), fill=255)
        out.paste(head, box, shape)
        d.ellipse(box, outline=ink, width=4)
    elif effect == "latte":
        out = _texture((640, 640), "#75452c", "#ba8258", (160, 12))
        d = ImageDraw.Draw(out)
        d.ellipse((20, 20, 620, 620), fill="#e6e2de", outline="#9a8672", width=9)
        d.ellipse((420, 240, 615, 400), outline="white", width=40)
        d.ellipse((60, 65, 544, 549), fill="#9a511c", outline="white", width=20)
        mask = Image.new("L", (414, 414))
        ImageDraw.Draw(mask).ellipse((14, 14, 400, 400), fill=255)
        latte = ImageOps.fit(ImageOps.grayscale(im), mask.size).filter(
            ImageFilter.GaussianBlur(2)
        )
        art = ImageOps.colorize(latte, "#8d461c", "#fff2c6")
        out.paste(art, (95, 100), mask.filter(ImageFilter.GaussianBlur(10)))
    else:
        out = _gradient((816, 520), "#101328", "#b4659e")
        rng = random.Random(17)
        d = ImageDraw.Draw(out)
        for x in range(0, 816, 51):
            y = rng.randrange(16, 310)
            d.rectangle(
                (x, y, x + 49, 520), fill=rng.choice(("#17253b", "#423051", "#141833"))
            )
            for yy in range(y + 5, 520, 14):
                for xx in range(x + 3, x + 47, 12):
                    d.rectangle(
                        (xx, yy, xx + 5, yy + 8),
                        fill=rng.choice(("#0f1329", "#74415e", "#fda943", "#9885ff")),
                    )
        d.rectangle((92, 52, 724, 450), fill="#161528", outline="#95fcff", width=4)
        d.rectangle((109, 74, 707, 412), fill="#090710")
        out.alpha_composite(ImageOps.pad(im, (598, 338), color="#090710"), (109, 74))
        _label(out, "T I M E S   S Q U A R E", (112, 416, 701, 445), 19, "#71dbe9")
    return out


def _space(im: Image.Image) -> Image.Image:
    w, h = im.size
    out = _gradient((w, h), "#0d0a2e", "#63336e")
    d = ImageDraw.Draw(out)
    rng = random.Random(15)
    for i in range(w * h // 340):
        x, y = rng.randrange(w), rng.randrange(h)
        size = 3 if i % 50 == 1 else 1
        color = rng.choice(("#fff9db", "#aaa2e2", "#d4ebff"))
        d.line((x - size, y, x + size, y), fill=color)
        d.line((x, y - size, x, y + size), fill=color)
    mask = ImageOps.invert(Image.radial_gradient("L")).resize((w, h))
    out.paste(im, (0, 0), ImageChops.multiply(im.getchannel("A"), mask))
    return out


def _glass(im: Image.Image) -> Image.Image:
    w, h = im.size
    rng = random.Random(47)
    layer = Image.new("RGBA", im.size)
    d = ImageDraw.Draw(layer)
    center = (round(w * 0.6), round(h * 0.4))
    for ray in range(21):
        angle = math.tau * (ray + rng.random()) / 21
        x, y = center
        for _ in range(30):
            length = rng.uniform(0.018, 0.09) * min(w, h)
            a = angle + rng.uniform(-0.35, 0.35)
            vx = round(length * math.cos(a))
            vy = round(length * math.sin(a))
            d.line((x + 1, y + 1, x + vx + 1, y + vy + 1), fill=(0, 0, 0, 88))
            d.line((x, y, x + vx, y + vy), fill=(230, 245, 255, 190))
            if rng.random() < 0.30:
                d.line((x, y, x + vy, y - vx), fill=(225, 245, 255, 140))
            x += vx
            y += vy
            if not (0 <= x < w and 0 <= y < h):
                break
    return Image.alpha_composite(im, layer)


def _compare(first: Image.Image, second: Image.Image | None) -> Image.Image:
    w, h = first.size
    bar = min(w, h) // 6
    out = Image.new("RGBA", (w * 2, h + bar), "#141414")
    if second is None:
        second = first
        small = first.resize((w // 12, h // 12))
        first = small.resize((w, h), Image.Resampling.NEAREST)
    out.alpha_composite(first, (0, bar))
    out.alpha_composite(ImageOps.pad(second, (w, h)), (w, bar))
    for x, label in [(0, "RTX OFF"), (w, "RTX ON")]:
        _label(out, label, (x, 0, x + w, bar), bar * 2 // 3, "#a5e554")
    return out


def render(
    effect: str,
    frame: Image.Image,
    options: Options,
    progress: float,
    second: Image.Image | None = None,
) -> Image.Image:
    _, defaults = SPECS[effect]
    o = {**defaults, **options}
    for key in ("text", "title", "channel", "button", "ticker", "subtitle"):
        if key in o:
            value = str(o[key]).replace("\\n", "\n").strip()
            if len(value) > 240 or value.count("\n") > 10:
                raise ValueError(
                    "Use up to 240 characters and 11 lines per text field."
                )
            o[key] = value or defaults[key]
    for key, (low, high) in RANGES.get(effect, {}).items():
        if not low <= o[key] <= high:
            raise ValueError(f"{key.title()} must be between {low} and {high}.")
    if effect in GENERATORS:
        if effect == "textrender":
            return _standalone(o)
        if effect in {"neon", "retro"}:
            return _title(effect, o)
        if effect in {"bsod", "winerror", "presidential", "hacker"}:
            return _dialog(effect, o)
        return _carving(effect, o["text"])
    # Avoid tiny illegible labels and unbounded canvases on panoramic uploads.
    w, h = frame.size
    scale = min(1024 / max(w, h), max(1, 256 / min(w, h)))
    im = frame
    if scale != 1:
        im = frame.resize(
            (max(1, round(w * scale)), max(1, round(h * scale))),
            Image.Resampling.LANCZOS,
        )
    if min(im.size) < 256:
        im = ImageOps.pad(im, (max(256, im.width), max(256, im.height)))
    if effect in ANIMATED:
        return _motion(effect, im, o, progress)
    if effect in {"speechbubble", "binoculars"}:
        return _mask(effect, im, o)
    if effect in {"timesquare", "latte", "bill"}:
        return _scene(effect, im)
    if effect in {
        "demotivate",
        "instantcamera",
        "paper",
        "youtube",
        "notresponding",
        "museum",
        "oldtv",
    }:
        return _framing(effect, im, o)
    if effect == "glass":
        return _glass(im)
    if effect == "universe":
        return _space(im)
    if effect == "rtx":
        return _compare(im, second)
    return _banner(effect, im, o)
