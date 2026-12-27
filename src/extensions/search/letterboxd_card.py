"""Render Letterboxd statistics with the same fonts as the status calendar."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from io import BytesIO

import discord
from cachetools.func import ttl_cache
from PIL import Image, ImageDraw

from utils.discovery import label
from utils.rich_text import text_font
from utils.views import ImageCard

_BG = "#111214"
_PANEL = "#1c1f23"
_TEXT = "#f3f5f7"
_MUTED = "#aebac9"
_MINT = "#a9dcd4"


@dataclass(frozen=True, slots=True)
class StatsCard:
    user: str
    total: int
    counts: tuple[int, ...]  # ½ through 5 stars
    hours: str
    genres: tuple[str, ...]
    directors: tuple[str, ...]
    coverage: str = ""

    @property
    def average(self) -> str:
        rated = sum(self.counts)
        if not rated:
            return "—"
        stars = sum(n * score for score, n in enumerate(self.counts, 1))
        return f"{stars / (2 * rated):.2f}"

    async def send(self, ctx) -> None:
        png = await asyncio.to_thread(render_stats, self)
        file = discord.File(BytesIO(png), "letterboxd-stats.png")
        await ctx.send(
            file=file,
            view=ImageCard(ctx, file, title=f"{label(self.user)}’s Letterboxd stats"),
            allowed_mentions=discord.AllowedMentions.none(),
        )


@ttl_cache(maxsize=64, ttl=900)
def render_stats(card: StatsCard) -> bytes:
    """Cache by the displayed values, so updates never reuse an old chart."""
    rated = sum(card.counts)
    rankings = [
        (name, items)
        for name, items in (
            ("Top genres", card.genres),
            ("Most watched directors", card.directors),
        )
        if items
    ]
    row_count = max((len(items) for _, items in rankings), default=0)
    ratings_y = 162
    panels_y = ratings_y + (302 if rated else 0)
    height = panels_y + (76 + 38 * row_count if rankings else 0) + 22
    image = Image.new("RGB", (960, height), _BG)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, color=_TEXT, anchor="lm", limit=0):
        font = text_font(value, size)
        if limit and font.getlength(value) > limit:
            while value and font.getlength(value + "…") > limit:
                value = value[:-1]
            value += "…"
        draw.text((x, y), value, fill=color, font=font, anchor=anchor)

    def panel(x, y, w, h):
        draw.rounded_rectangle((x, y, x + w - 1, y + h - 1), radius=15, fill=_PANEL)

    metrics = [("Films watched", f"{card.total:,}", "")]
    if card.hours:
        metrics.append(("Watch time", card.hours, card.coverage))
    if rated:
        metrics.append(("Average rating", card.average, "/ 5"))
    width = 912 // len(metrics)
    for i, (name, value, note) in enumerate(metrics):
        x = 30 + width * i
        panel(x, 30, width - 12, 118)
        text(x + 21, 59, name, 18, _MUTED)
        size = 34 if len(value) < 11 else 28
        text(x + 20, 106, value, size, limit=width - 51)
        if name == "Average rating":
            text(
                x + 32 + text_font(value, size).getlength(value), 110, note, 21, _MUTED
            )
        elif note:
            text(x + width - 32, 59, note, 14 if len(note) < 15 else 12, _MUTED, "rm")

    if rated:
        panel(30, ratings_y, 900, 288)
        text(54, ratings_y + 33, "Ratings", 22)
        text(906, ratings_y + 33, f"{rated:,} rated", 17, _MUTED, "rm")
        baseline = ratings_y + 234
        for i, count in enumerate(card.counts):
            x = 102 + i * 84
            h = max(3, round(144 * count / max(card.counts)))
            if count:
                draw.rounded_rectangle(
                    (x - 30, baseline - h, x + 30, baseline),
                    radius=min(7, h // 2),
                    fill=_MINT,
                )
            text(
                x, baseline - 19 - h, f"{count:,}", 18, _TEXT if count else _MUTED, "mm"
            )
            text(x, baseline + 26, f"{(i + 1) / 2:.1f}", 17, _MUTED, "mm")

    for i, (name, items) in enumerate(rankings):
        width = 912 // len(rankings)
        x = 30 + width * i
        panel(x, panels_y, width - 12, 68 + 38 * row_count)
        text(x + 24, panels_y + 32, name, 21)
        for j, item in enumerate(items):
            y = panels_y + 76 + j * 38
            text(x + 25, y, str(j + 1), 18, _MINT)
            text(x + 56, y, item, 19, "#d5dde7", limit=width - 90)

    output = BytesIO()
    image.save(output, "PNG")
    return output.getvalue()
