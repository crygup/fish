from __future__ import annotations

import datetime
import math
from bisect import bisect_right
from io import BytesIO
from typing import Any

from PIL import Image, ImageDraw

from utils.rich_text import text_font

STATUS_COLORS: dict[str, tuple[int, int, int]] = {
    "online": (67, 181, 129),
    "idle": (250, 166, 26),
    "dnd": (240, 71, 71),
    "offline": (116, 127, 141),
}
STATUS_ORDER = ("online", "idle", "dnd", "offline")


def merged_hourly_statuses(
    rows: list[Any],
    primary_guild_id: int | None,
    start_date: datetime.date,
    now: datetime.datetime,
    zone: datetime.tzinfo,
    days: int = 31,
) -> list[list[tuple[str, bool] | None]]:
    """One local cell per hour. Count elapsed seconds in UTC across DST changes."""
    midnight = datetime.datetime.combine(start_date, datetime.time.min, tzinfo=zone)
    # A skipped hour has zero duration; both folds of a repeated hour share a cell.
    boundaries = [
        (midnight + datetime.timedelta(hours=i)).timestamp() for i in range(days * 24 + 1)
    ]
    end = min(boundaries[-1], now.timestamp())
    # Choose the best-covered server per hour, preferring this server on ties.
    # Shared guilds must never multiply a member's activity.
    totals: dict[tuple[int, int], dict[str, float]] = {}
    for row in rows:
        cursor = max(row["started_at"].timestamp(), boundaries[0])
        stop = min((row["ended_at"] or now).timestamp(), end)
        hour = bisect_right(boundaries, cursor) - 1
        while cursor < stop:
            until = min(stop, boundaries[hour + 1])
            if until > cursor:
                counts = totals.setdefault((hour, row["guild_id"]), {})
                status = row["status"]
                counts[status] = counts.get(status, 0) + (until - cursor)
            cursor = until
            hour += 1

    best: dict[int, tuple[float, bool, int]] = {}
    result: list[list[tuple[str, bool] | None]] = [[None] * 24 for _ in range(days)]
    for (hour, guild_id), counts in totals.items():
        covered = sum(counts.values())
        score = (covered, guild_id == primary_guild_id, -guild_id)
        if hour in best and score <= best[hour]:
            continue
        best[hour] = score
        dominant = max(STATUS_ORDER, key=lambda status: counts.get(status, 0))
        duration = min(end, boundaries[hour + 1]) - boundaries[hour]
        result[hour // 24][hour % 24] = (dominant, covered < duration - 1)
    return result


def render_status_calendar(
    username: str,
    start_date: datetime.date,
    rows: list[Any],
    primary_guild_id: int | None,
    now: datetime.datetime,
    zone: datetime.tzinfo,
) -> BytesIO:
    statuses = merged_hourly_statuses(rows, primary_guild_id, start_date, now, zone)
    columns = 7
    first_weekday = start_date.weekday()
    weeks = math.ceil((first_weekday + len(statuses)) / columns)
    width = 920
    margin = 42
    gap = 10
    cell_width = (width - margin * 2 - gap * (columns - 1)) // columns
    cell_height = 86
    grid_y = 92
    height = grid_y + weeks * cell_height + (weeks - 1) * gap + 94
    canvas = Image.new("RGB", (width, height), (17, 18, 20))
    draw = ImageDraw.Draw(canvas)
    label_font = text_font("", 17)
    date_font = text_font("", 16)
    legend_font = text_font("", 16)

    for column, label in enumerate(("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")):
        x = margin + column * (cell_width + gap)
        draw.text((x + 4, 50), label, font=label_font, fill=(174, 177, 185))

    for index, hours in enumerate(statuses):
        slot = first_weekday + index
        row, column = divmod(slot, columns)
        x = margin + column * (cell_width + gap)
        y = grid_y + row * (cell_height + gap)
        observed = {status for status in hours if status is not None}
        tile_width = cell_width + 1
        tile_height = cell_height + 1
        tile = Image.new("RGB", (tile_width, tile_height), (43, 45, 49))
        tile_draw = ImageDraw.Draw(tile)
        for hour, cell in enumerate(hours):
            if cell is None:
                continue
            status, partial = cell
            left = round(hour * tile_width / 24)
            right = round((hour + 1) * tile_width / 24)
            tile_draw.rectangle(
                (left, tile_height // 2 if partial else 0, max(left, right - 1), tile_height - 1),
                fill=STATUS_COLORS[status],
            )
        mask = Image.new("L", (tile_width, tile_height), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, tile_width - 1, tile_height - 1),
            radius=8,
            fill=255,
        )
        canvas.paste(tile, (x, y), mask)
        day = start_date + datetime.timedelta(days=index)
        text_color = (250, 250, 250) if observed else (136, 139, 147)
        draw.text(
            (x + 10, y + 9),
            day.strftime("%b %d"),
            font=date_font,
            fill=text_color,
            stroke_width=2,
            stroke_fill=(17, 18, 20),
        )
        if not observed:
            draw.text(
                (x + 10, y + 49),
                "No data",
                font=date_font,
                fill=text_color,
            )

    legend_y = height - 62
    legend_x = margin
    for status in STATUS_ORDER:
        draw.rounded_rectangle(
            (legend_x, legend_y, legend_x + 22, legend_y + 22),
            radius=5,
            fill=STATUS_COLORS[status],
        )
        draw.text(
            (legend_x + 31, legend_y - 2),
            "DND" if status == "dnd" else status.title(),
            font=legend_font,
            fill=(220, 221, 225),
        )
        legend_x += 142
    draw.text((legend_x, legend_y + 2), "Half bar = partial data", font=label_font, fill=(220, 221, 225))

    output = BytesIO()
    canvas.save(output, "PNG", optimize=True)
    output.seek(0)
    return output
