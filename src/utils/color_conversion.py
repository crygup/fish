"""Local HEX, RGB and HSL conversions for the convert command."""

from __future__ import annotations

import colorsys
import re

from .unit_conversion import ConversionError

_TARGET = re.compile(r"(?: *(?:into|to|in|as|->|→) *| |(?<=\)))(hex|rgb|hsl)$")
_SOURCE = re.compile(r"(hex|rgba?|hsla?)(?=$|[ (:#0-9+-]) *:? *")
_USAGE = "Use a color like `#5865F2`, `rgb(255, 0, 0)` or `hsl(120, 100%, 50%)`."


def _hex_rgb(value: str) -> tuple[int, int, int]:
    digits = re.sub(r"^(?:#|0x)", "", value)
    if not re.fullmatch(r"[a-f0-9]{3}(?:[a-f0-9]{3})?", digits):
        raise ConversionError("Use 3 or 6 hex digits, like `#abc` or `#5865F2`.")
    if len(digits) == 3:
        digits = "".join(digit * 2 for digit in digits)
    r, g, b = bytes.fromhex(digits)
    return r, g, b


def _number(value: str, limit: int, label: str) -> float:
    if not re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)", value):
        raise ConversionError(_USAGE)
    number = float(value)
    if not 0 <= number <= limit:
        raise ConversionError(f"{label} must be between 0 and {limit}.")
    return number


def _byte(value: float) -> int:
    # Remove tiny floating-point errors before rounding half channels up.
    return int(round(value, 10) + 0.5)


def _channel(value: str) -> int:
    if value.endswith("%"):
        return _byte(_number(value[:-1], 100, "RGB percentages") * 255 / 100)
    return _byte(_number(value, 255, "RGB channels"))


def _hsl_label(hue: float, saturation: float, lightness: float) -> str:
    return (
        f"hsl({round(hue, 2):g}, {round(saturation, 2):g}%, {round(lightness, 2):g}%)"
    )


def convert_color(expression: str) -> str | None:
    """Return a color equation, or None to leave non-color inputs untouched."""
    value = " ".join(expression.casefold().split())
    if not value or "://" in value or re.search(r"(?:^| )--?(?:format|f) ", value):
        return None

    target = None
    if match := _TARGET.search(value):
        target = match[1]
        value = value[: match.start()].strip()

    if prefix := _SOURCE.match(value):
        source = prefix[1]
        if source in {"rgba", "hsla"}:
            raise ConversionError("Use RGB or HSL without an alpha channel.")
        value = value[prefix.end() :]
    elif target and (suffix := re.search(r" (hex|rgb|hsl)$", value)):
        source = suffix[1]
        value = value[: suffix.start()]
    elif value.startswith(("#", "0x")) or (
        target and re.fullmatch(r"[a-f0-9]+", value)
    ):
        source = "hex"
    elif target:
        angle = "°" in value or "deg" in value
        source = "hsl" if angle or value.count("%") == 2 else "rgb"
    else:
        # Bare hex can be a temperature (67f), currency (100cad), or user ID.
        return None

    if not target and re.search(r"(?: |\))(?:into|to|in|as|->|→)(?: |$)", value):
        raise ConversionError("Choose HEX, RGB or HSL as the target color format.")

    if value.startswith("(") and value.endswith(")"):
        value = value[1:-1].strip()

    if source == "hex":
        rgb = _hex_rgb(value)
    else:
        parts = value.split(",") if "," in value else value.split()
        if len(parts) != 3:
            raise ConversionError(_USAGE)
        a, b, c = (part.strip() for part in parts)
        if source == "rgb":
            rgb = _channel(a), _channel(b), _channel(c)
        else:
            hue = _number(re.sub(r"(?:deg|°)$", "", a), 360, "Hue")
            saturation = _number(b.removesuffix("%"), 100, "Saturation")
            lightness = _number(c.removesuffix("%"), 100, "Lightness")
            r, g, b = colorsys.hls_to_rgb(hue / 360, lightness / 100, saturation / 100)
            rgb = _byte(r * 255), _byte(g * 255), _byte(b * 255)

    if source != "hsl":
        h, light, s = colorsys.rgb_to_hls(*(channel / 255 for channel in rgb))
        hue, saturation, lightness = h * 360, s * 100, light * 100
    labels = {
        "hex": "#%02X%02X%02X" % rgb,
        "rgb": f"rgb{rgb}",
        "hsl": _hsl_label(hue, saturation, lightness),
    }
    if target:
        return f"{labels[source]} = {labels[target]}"
    first = labels.pop(source)
    return " = ".join((first, *labels.values()))
