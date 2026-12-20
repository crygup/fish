"""Draw lettering with two emoji tiles, keeping small grids copyable in chat."""

from __future__ import annotations

from io import BytesIO
from textwrap import wrap

from PIL import Image, ImageDraw, ImageOps

from utils.rich_text import text_font, tokenize_inline_text

from .runtime import cancellable_to_thread


def parse(text: str) -> tuple[str, str, str]:
    text = text.strip()
    tiles = ["😂", "🅱️"]
    for index in range(2):
        token = tokenize_inline_text(text)[0]
        if token.kind != "image":
            break
        tiles[index] = token.value
        text = text[len(token.value) :].lstrip()
    if not text:
        raise ValueError("Give me some text to draw, e.g. `fish emojify 🔥 💀 lol`.")
    if len(text) > 80:
        raise ValueError("Use up to 80 characters for emoji lettering.")
    if tiles[0].replace("\ufe0f", "") == tiles[1].replace("\ufe0f", ""):
        raise ValueError("Choose different background and foreground emojis.")
    return tiles[0], tiles[1], " ".join(text.split()).upper()


# Each digit is one three-bit row. A compact font fits LOL in 13 emoji columns.
_GLYPHS = {
    "A": "25755", "B": "65656", "C": "34443", "D": "65556", "E": "74647",
    "F": "74644", "G": "34553", "H": "55755", "I": "72227", "J": "11152",
    "K": "55655", "L": "44447", "O": "25552", "P": "65644", "Q": "25573",
    "R": "65655", "S": "34216", "T": "72222", "U": "55557", "V": "55552",
    "X": "55255", "Y": "55222", "Z": "71247", "0": "75557", "1": "26227",
    "2": "61247", "3": "61216", "4": "55711", "5": "74616", "6": "34757",
    "7": "71122", "8": "75757", "9": "75716", "!": "22202", "?": "61202",
    ".": "00002", "-": "00700", " ": "00000",
    "M": (17, 27, 21, 17, 17), "N": (17, 25, 21, 19, 17), "W": (17, 17, 21, 27, 17),
}


def _line(text: str) -> Image.Image:
    if all(c in _GLYPHS for c in text):
        rows = ["" for _ in range(5)]
        for char in text:
            glyph = _GLYPHS[char]
            width = 3 if isinstance(glyph, str) else 5
            for y, row in enumerate(glyph):
                rows[y] += f"{int(row):0{width}b}0"
        pixels = bytes(int(bit) for row in rows for bit in row[:-1])
        return Image.frombytes("L", (len(rows[0]) - 1, 5), pixels)

    # Use Fishie's script-aware fonts for other alphabets and punctuation.
    font = text_font(text, 12)
    left, top, right, bottom = map(int, font.getbbox(text))
    mask = Image.new("L", (right - left, bottom - top))
    ImageDraw.Draw(mask).text((-left, -top), text, font=font, fill=255)
    return mask.point([0] * 100 + [1] * 156)


def layout(text: str) -> Image.Image:
    lines = [_line(line) for line in wrap(text, width=12)]
    width = max(line.width for line in lines) + 2
    mask = Image.new("L", (width, sum(line.height + 1 for line in lines) + 1))
    y = 1
    for line in lines:
        mask.paste(line, ((width - line.width) // 2, y))
        y += line.height + 1
    if not mask.getbbox():
        raise ValueError("Give me some visible text to draw.")
    return mask


def as_message(mask: Image.Image, background: str, foreground: str) -> str | None:
    if mask.width > 13 or mask.height > 9:
        return None
    tiles = (background, foreground)
    pixels = mask.tobytes()
    message = "\n".join(
        "".join(tiles[bit] for bit in pixels[i : i + mask.width])
        for i in range(0, len(pixels), mask.width)
    )
    return message if len(message.encode("utf-16-le")) <= 4000 else None


@cancellable_to_thread
def as_image(mask: Image.Image, background: bytes, foreground: bytes) -> BytesIO:
    size = min(40, 1600 // max(mask.size))
    tiles = []
    for data in (background, foreground):
        with Image.open(BytesIO(data)) as source:
            tiles.append(ImageOps.pad(source.convert("RGBA"), (size, size)))
    output = Image.new("RGBA", (mask.width * size, mask.height * size))
    for index, bit in enumerate(mask.tobytes()):
        y, x = divmod(index, mask.width)
        output.paste(tiles[bit], (x * size, y * size))
    buf = BytesIO()
    output.save(buf, "PNG")
    buf.seek(0)
    return buf
