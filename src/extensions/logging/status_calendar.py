from __future__ import annotations

import datetime
import math
from collections import defaultdict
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


async def fetch_calendar_rows(
    pool: Any,
    user_id: int,
    start_date: datetime.date,
    now: datetime.datetime,
    zone: datetime.tzinfo,
    *,
    owner: bool,
    primary_guild_id: int | None = None,
) -> list[Any]:
    # Apply visibility *before* selecting the last observation before the grid.
    return await pool.fetch(
        """
        WITH visible AS (
            SELECT guild_id, status, started_at, ended_at
            FROM user_status_intervals
            WHERE user_id = $1 AND started_at < $2
              AND ($4 OR guild_id = $5 OR guild_id NOT IN (
                  SELECT guild_id FROM guild_settings WHERE NOT history_public
              ))
        )
        SELECT * FROM visible WHERE ended_at IS NULL OR ended_at > $3
        UNION ALL
        (SELECT * FROM visible WHERE ended_at <= $3
         ORDER BY ended_at DESC, (status = 'offline'), started_at DESC, guild_id
         LIMIT 1)
        """,
        user_id,
        now,
        datetime.datetime.combine(start_date, datetime.time.min, tzinfo=zone),
        owner,
        primary_guild_id,
    )


def hourly_status_activity(
    rows: list[Any],
    start_date: datetime.date,
    now: datetime.datetime,
    zone: datetime.tzinfo,
    days: int = 31,
) -> list[list[dict[str, Any] | None]]:
    """One local cell per hour. Count elapsed seconds in UTC across DST changes."""
    midnight = datetime.datetime.combine(start_date, datetime.time.min, tzinfo=zone)
    # A skipped hour has zero duration; both folds of a repeated hour share a cell.
    boundaries = [
        (midnight + datetime.timedelta(hours=i)).timestamp() for i in range(days * 24 + 1)
    ]
    end = min(boundaries[-1], now.timestamp())
    # Sweep the combined timeline once. An overlapping offline interval does
    # not disprove activity seen in another server. Among live observations,
    # take the most recent change, never count the same instant twice.
    events = []
    last = None
    last_end = -math.inf
    for i, row in enumerate(rows):
        started = row["started_at"].timestamp()
        ended = (row["ended_at"] or now).timestamp()
        if ended <= boundaries[0]:
            if ended > last_end:
                last, last_end = row["status"], ended
            continue
        if started < end and ended > started:
            events.append((started, True, i))
            events.append((ended, False, i))
    events.sort()
    active: dict[int, tuple[bool, float, int, str]] = {}
    result: list[list[dict[str, Any] | None]] = [[None] * 24 for _ in range(days)]
    index = 0
    for hour, start in enumerate(boundaries[:-1]):
        if start >= end:
            break
        stop = min(end, boundaries[hour + 1])
        counts: dict[str, float] = defaultdict(float)
        cursor = start
        while cursor < stop:
            while index < len(events) and events[index][0] <= cursor:
                when, opening, i = events[index]
                index += 1
                if opening:
                    status = rows[i]["status"]
                    active[i] = (status != "offline", when, -rows[i]["guild_id"], status)
                else:
                    active.pop(i)
            until = min(stop, events[index][0]) if index < len(events) else stop
            if active:
                last = max(active.values())[-1]
            # Carry the last actual status through gaps, not the last hour's color.
            if last:
                counts[last] += until - cursor
            cursor = until
        if not counts:
            continue
        dominant = max(STATUS_ORDER, key=lambda status: counts.get(status, 0))
        result[hour // 24][hour % 24] = {
            "status": dominant,
            "partial": sum(counts.values()) < stop - start - 1,
            "seconds": dict(counts),
        }
    return result


def merged_hourly_statuses(
    rows: list[Any],
    start_date: datetime.date,
    now: datetime.datetime,
    zone: datetime.tzinfo,
    days: int = 31,
) -> list[list[tuple[str, bool] | None]]:
    activity = hourly_status_activity(rows, start_date, now, zone, days)
    return [
        [(cell["status"], cell["partial"]) if cell else None for cell in day]
        for day in activity
    ]


def render_status_calendar(
    username: str,
    start_date: datetime.date,
    rows: list[Any],
    now: datetime.datetime,
    zone: datetime.tzinfo,
) -> BytesIO:
    statuses = merged_hourly_statuses(rows, start_date, now, zone)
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
        legend_x += (width - 2 * margin - 100) // 3

    output = BytesIO()
    canvas.save(output, "PNG", optimize=True)
    output.seek(0)
    return output
