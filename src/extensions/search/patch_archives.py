"""Blizzard's monthly retail notes and Valve's Deadlock updates."""

from __future__ import annotations

import asyncio
import re
from datetime import date, datetime
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from discord.ext import commands

from utils.discovery import lookup

from . import steam_patches
from .patches import _OVERWATCH, Patch, _pages

_MIRROR = "https://www.deadlockpatchnotes.com"
_INDEX = f"{_MIRROR}/api/v1/patches"


def _overwatch(html: str) -> tuple[list[Patch], str | None]:
    soup = BeautifulSoup(html, "lxml")
    by_day: dict[date, list[str]] = {}
    for patch in soup.select(".PatchNotes-patch"):
        anchor = patch.select_one(".anchor[id]")
        title = patch.select_one(".PatchNotes-patchTitle")
        if not anchor or (title and "technical test" in title.get_text().lower()):
            continue
        try:
            day = date.fromisoformat(str(anchor["id"]).removeprefix("patch-"))
        except ValueError:
            continue

        # Older notes are plain paragraphs, headings and lists, without
        # Blizzard's modern section/hero/ability wrappers.
        lines = []
        ability = ""
        for node in patch.select(
            "h1, h2, h3, h4, h5, h6, .PatchNotesGeneralUpdate-title, "
            ".PatchNotesAbilityUpdate-name, p, li"
        ):
            if node is title or (node.name == "p" and node.find_parent("li")):
                continue
            text = node.get_text(" ", strip=True)
            if node.name in ("li", "p"):
                if node.name == "li" and node.find("li"):
                    # Preserve nested bullets without also printing them in their parent.
                    text = " ".join(
                        str(s)
                        for s in node.find_all(string=True)
                        if s.find_parent("li") is node
                    )
                kind = "item" if node.name == "li" else "text"
                lines.append((kind, f"{ability}: {text}" if ability else text))
                ability = ""
            elif "PatchNotesAbilityUpdate-name" in (node.get("class") or ()):
                ability = text
            else:
                lines.append(("heading", text))
                ability = ""
        if pages := _pages(lines):
            # Some legacy entries share an anchor (e.g. January 8, 2019).
            by_day.setdefault(day, []).extend(pages)

    notes: list[Patch] = [
        (
            f"{day:%B} {day.day}, {day.year}",
            f"{_OVERWATCH}{day:%Y/%m}/#patch-{day}",
            pages,
        )
        for day, pages in by_day.items()
    ]

    # Follow the publisher's previous month, including skips in the archive.
    older = soup.select_one(".PatchNotesPaginationLink--prev")
    if older:
        try:
            month = date(int(str(older["data-year"])), int(str(older["data-month"])), 1)
        except (KeyError, ValueError):
            raise commands.BadArgument("I couldn't read Overwatch's archive.") from None
        return notes, f"{month:%Y/%m}/"
    if not notes:
        raise commands.BadArgument("I couldn't load Overwatch patch notes right now.")
    return notes, None


def _steam_date(title: str) -> date:
    # Valve may publish several earlier updates together. Prefer the actual
    # update date to the Steam publication date appended by steam_patches.
    if match := re.search(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{4}\b", title):
        return datetime.strptime(match[0].replace("/", "-"), "%m-%d-%Y").date()
    return datetime.strptime(title.rsplit(" · ", 1)[-1], "%b %d, %Y").date()


def _deadlock_index(data: dict[str, Any], recent: list[Patch]) -> list[Patch]:
    # The community archive transcribes Valve's forum posts, which predate
    # Steam's news feed and include additional mid-patch hotfixes.
    dated = []
    steam_dates = set()
    for note in recent:
        try:
            day = _steam_date(note[0])
        except ValueError:
            day = date.max
        dated.append((day, note))
        steam_dates.add(day)

    for patch in data.get("patches") or ():
        if not isinstance(patch, dict):
            continue
        slug = str(patch.get("slug", ""))
        if not re.fullmatch(r"[\w-]+", slug):
            continue
        for i, block in enumerate(patch.get("releaseTimeline") or ()):
            if not isinstance(block, dict):
                continue
            block_id = str(block.get("id", ""))
            if not re.fullmatch(r"[\w-]+", block_id):
                continue
            try:
                # The first block's date is in the slug even for older
                # records without releaseDate. releasedAt can be a day later.
                if i == 0:
                    day = datetime.strptime(slug[:10], "%m-%d-%Y").date()
                else:
                    stamp = block.get("releaseDate") or block.get("releasedAt")
                    day = date.fromisoformat(str(stamp)[:10])
            except ValueError:
                continue
            if day in steam_dates:
                continue
            title = str(patch.get("title") or "Update") if not i else "Hotfix"
            if not re.search(r"\d{2}-\d{2}-\d{4}", title):
                title += f" · {day:%b %d, %Y}"
            url = f"{_MIRROR}/patches/{slug}#timeline-{block_id}"
            dated.append((day, (title, url, None)))
    dated.sort(key=lambda item: item[0], reverse=True)
    return [note for _, note in dated]


async def fetch_pages(session: aiohttp.ClientSession, game: str, url: str) -> list[str]:
    """Fetch only the selected update or hotfix, never an arbitrary article URL."""
    match = re.fullmatch(
        re.escape(_MIRROR) + r"/patches/([\w-]+)#timeline-([\w-]+)", url
    )
    if game != "Deadlock" or not match:
        raise commands.BadArgument("Invalid patch link.")
    data = await lookup(session, "Deadlock Patch Notes", f"{_INDEX}/{match[1]}")
    timeline = data.get("releaseTimeline") if isinstance(data, dict) else None
    for block in timeline or ():
        if not isinstance(block, dict) or block.get("id") != match[2]:
            continue
        lines = []
        for change in block.get("changes") or ():
            text = change.get("text") if isinstance(change, dict) else None
            if not isinstance(text, str) or not text.strip("-= "):
                continue
            heading = text.startswith("[") and text.endswith("]")
            heading = heading or text.endswith(":")
            lines.append(("heading" if heading else "item", text.removeprefix("- ")))
        if pages := _pages(lines):
            return pages
    raise commands.BadArgument("I couldn't load that Deadlock patch right now.")


async def fetch_batch(
    session: aiohttp.ClientSession, game: str, cursor: str | int | None
) -> tuple[list[Patch], str | int | None]:
    if game == "Overwatch":
        html = await lookup(session, game, _OVERWATCH + str(cursor or ""), html=True)
        return await asyncio.to_thread(_overwatch, html)

    if isinstance(cursor, str):
        # If the mirror was down on the first request, continue from the
        # last Steam event instead of presenting it as the end of history.
        return await steam_patches.fetch_batch(session, game, cursor)

    page = cursor or 1
    archive = lookup(
        session, "Deadlock Patch Notes", _INDEX, params={"page": page, "limit": 50}
    )
    recent: list[Patch] = []
    if page == 1:
        # Steam is the freshest source; use its full notes for recent releases
        # and supplement them with the archive's more complete history.
        steam, data = await asyncio.gather(
            steam_patches.fetch_batch(session, game, None),
            archive,
            return_exceptions=True,
        )
        if isinstance(steam, tuple):
            recent, _ = steam
            if isinstance(data, commands.BadArgument):
                return steam
        elif not isinstance(steam, commands.BadArgument):
            raise steam
        if isinstance(data, BaseException):
            raise data
    else:
        data = await archive
    if not isinstance(data, dict) or not isinstance(data.get("pagination"), dict):
        raise commands.BadArgument("I couldn't read the Deadlock patch archive.")
    notes = _deadlock_index(data, recent)
    total = data["pagination"].get("totalPages")
    return notes, page + 1 if isinstance(total, int) and page < total else None
