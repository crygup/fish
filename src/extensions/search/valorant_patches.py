"""Riot's full VALORANT patch index and individually loaded articles."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from discord.ext import commands

from utils.discovery import lookup

from .patches import _pages

_SITE = "https://playvalorant.com"
_INDEX = f"{_SITE}/en-us/news/tags/patch-notes/"
_UNAVAILABLE = "I couldn't load Valorant patch notes right now."


def _blades(html: str) -> list[dict[str, Any]]:
    # Riot renders only the first 12 cards, but ships the complete grid as JSON.
    script = BeautifulSoup(html, "lxml").select_one("script#__NEXT_DATA__")
    try:
        data = json.loads(script.string if script and script.string else "")
        blades = data["props"]["pageProps"]["page"]["blades"]
    except (ValueError, KeyError, TypeError):
        raise commands.BadArgument(_UNAVAILABLE) from None
    if not isinstance(blades, list):
        raise commands.BadArgument(_UNAVAILABLE)
    return [blade for blade in blades if isinstance(blade, dict)]


def _index(html: str) -> list[tuple[str, str, None]]:
    notes = []
    for blade in _blades(html):
        items = blade.get("items")
        if blade.get("type") != "articleCardGrid" or not isinstance(items, list):
            continue
        for item in items:
            try:
                path = item["action"]["payload"]["url"]
                title = item["title"]
                day = datetime.fromisoformat(item["publishedAt"])
            except (KeyError, TypeError, ValueError):
                continue
            if not isinstance(path, str) or not re.fullmatch(
                r"/en-us/news/(?:[\w-]+/)*[\w-]+/?", path
            ):
                continue
            if not isinstance(title, str) or not title.strip():
                continue
            # Some newer links omit the slash, which triggers a 307 redirect.
            url = f"{_SITE}{path.rstrip('/')}/"
            title = title.removeprefix("VALORANT Patch Notes ")
            notes.append((f"Patch {title} · {day:%b %d, %Y}", url, None))
    if not notes:
        raise commands.BadArgument(_UNAVAILABLE)
    return notes


def _article(html: str) -> list[str]:
    # Older articles use patchNotesRichText, newer ones articleRichText.
    bodies = [
        rich["body"]
        for blade in _blades(html)
        if isinstance(rich := blade.get("richText"), dict)
        and isinstance(rich.get("body"), str)
    ]
    soup = BeautifulSoup("\n".join(bodies), "lxml")
    for br in soup.find_all("br"):
        br.replace_with(" ")
    lines = []
    headings: dict[str, str] = {}
    for node in soup.select("h1, h2, h3, h4, h5, h6, p, li"):
        if node.name == "li":
            # Nested lists contain both the ability name and individual changes.
            text = "".join(s for s in node.strings if s.find_parent("li") is node)
            lines.append(("item", text))
        elif node.name == "p":
            if not node.find_parent("li"):
                lines.append(("text", node.get_text()))
        else:
            # Keep platform headings (PC / console) on their subsections.
            headings = {k: v for k, v in headings.items() if k < node.name}
            headings[node.name] = node.get_text(" ", strip=True)
            lines.append(("heading", " · ".join(headings.values())))
    pages = _pages(lines)
    if not pages:
        raise commands.BadArgument(_UNAVAILABLE)
    return pages


async def fetch_batch(
    session: aiohttp.ClientSession, game: str, cursor: object
) -> tuple[list[tuple[str, str, None]], None]:
    html = await lookup(session, game, _INDEX, html=True)
    return await asyncio.to_thread(_index, html), None


async def fetch_pages(session: aiohttp.ClientSession, game: str, url: str) -> list[str]:
    html = await lookup(session, game, url, html=True)
    return await asyncio.to_thread(_article, html)
