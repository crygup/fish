"""Publisher patch notes from Steam, including the retired CS:GO archive."""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime
from typing import Any

import aiohttp
from bs4 import BeautifulSoup
from discord.ext import commands

from utils.discovery import lookup

from .patches import Patch, _pages, _steam_lines

_APPS = {
    "Counter-Strike": 730,
    "Deadlock": 1422450,
    "The Binding of Isaac": 250900,
    "Risk of Rain 2": 632360,
}
_EVENTS = "https://store.steampowered.com/events/ajaxgetadjacentpartnerevents/"
_BATCH = 40
_ISAAC_102 = "https://steamcommunity.com/app/250900/discussions/0/613941122878237053/"
_MISSING_CHANGELOG = "https://newtextdocument.com/f072e8cd1e"

# Valve moved its release notes to Steam in February 2023. The old blog
# redirects to the news homepage, so link to the archived text itself.
_REPO = "ckreisl/cs-updates-as-json"
_FILE = "dc089c7b2b2abf28a88a45d125a307c5230d5a9a/data/csgo/updates_combined_raw.json"
_CSGO = f"https://raw.githubusercontent.com/{_REPO}/{_FILE}"
_STEAM_UPDATES = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"


def _is_patch(
    appid: int, title: str, tagged: bool, kind: int | None, body: str
) -> bool:
    if appid == 1422450:
        # Valve also publishes gameplay updates as ordinary announcements.
        return (
            tagged
            or kind == 14
            or bool(re.search(r"\b(?:patch(?: notes)?|hotfix|update)\b", title, re.I))
        )
    if appid == 730:
        # Valve posts tournament and feature announcements alongside updates.
        return tagged and bool(
            re.search(r"\b(?:release notes?|hotfix|patch|update)\b", title, re.I)
        )
    if re.search(
        r"\b(?:preview|pricing|incoming|dev diary|dev thoughts)\b", title, re.I
    ):
        return False
    if tagged:
        # This was tagged as patch notes but previews an upcoming patch.
        return title != "The Binding of Mewsaac?"
    if appid == 250900:
        return bool(
            re.search(r"\b(?:patch|hotfix|update|changelog)\b", title, re.I)
            or re.search(r"\bchangelog\b", body, re.I)
            or kind == 14
        )
    # RoR2's major DLC releases include full changelogs. Ordinary community
    # updates, developer reports and a duplicate Devotion announcement don't.
    return bool(
        re.search(
            r"\b(?:patch|hotfix|content update|anniversary update)\b", title, re.I
        )
        or (kind == 13 and "update" in title.lower())
        or (kind == 14 and "[*]" in body)
    )


def _events(
    appid: int, events: list[dict[str, Any]], cursor: str | None
) -> tuple[list[Patch], str | None]:
    notes: list[Patch] = []
    # With gidevent Steam includes the starting event, then count_after older ones.
    if (
        cursor
        and events
        and isinstance(events[0], dict)
        and events[0].get("gid") == cursor
    ):
        events = events[1:]
    for event in events:
        if not isinstance(event, dict) or event.get("appid") != appid:
            continue
        gid = str(event.get("gid", ""))
        title = str(event.get("event_name") or "").strip()
        stamp = event.get("rtime32_start_time")
        if not isinstance(stamp, int) or not 0 < stamp < 10**10:
            continue
        day = datetime.fromtimestamp(stamp, UTC)
        if appid == 730 and day < datetime(2023, 2, 1, tzinfo=UTC):
            return notes, "csgo"
        article = event.get("announcement_body")
        if not gid.isdecimal() or not title or not isinstance(article, dict):
            continue
        body = article.get("body")
        kind = event.get("event_type")
        tags = article.get("tags")
        tagged = kind == 12 or (isinstance(tags, list) and "patchnotes" in tags)
        if not isinstance(body, str) or not _is_patch(appid, title, tagged, kind, body):
            continue
        if not re.search(r"\b\d{1,2}[-/]\d{1,2}[-/]\d{2,4}\b", title):
            title += f" · {day:%b %d, %Y}"
        if appid == 250900:
            if _ISAAC_102.removeprefix("https://") in body:
                notes.append((title, _ISAAC_102, None))
                continue
            body = body.replace(
                _MISSING_CHANGELOG,
                "(The original off-site changelog is no longer available.)",
            )
        if pages := _pages(_steam_lines(body)):
            url = f"https://store.steampowered.com/news/app/{appid}/view/{gid}"
            notes.append((title, url, pages))

    if len(events) >= _BATCH and isinstance(events[-1], dict):
        last = str(events[-1].get("gid", ""))
        if last.isdecimal() and last != cursor:
            return notes, last
    return notes, None


def _blog(records: list[dict[str, str]]) -> list[Patch]:
    notes: list[Patch] = []
    for index, record in reversed(list(enumerate(records))):
        # Skip the overlapping Steam years, directory entry and promo.
        if "blog.counter-strike.net/" not in record["link"] or record[
            "timestamp"
        ].endswith("Feb, 2023"):
            continue
        title, _, body = record["entry"].strip().split("\n", 2)
        if not re.search(r"\b(?:release|patch|update)\b", title, re.I):
            continue
        body = body.split("\nTweet")[0]
        body = re.sub(r"^[–—]+\s*", "- ", body, flags=re.M)
        if pages := _pages(_steam_lines(body)):
            # The pinned snapshot has one six-line JSON object per post.
            url = f"https://github.com/{_REPO}/blob/{_FILE}#L{6 * (index + 1)}"
            notes.append((f"CS:GO · {title.removeprefix('CS:GO – ')}", url, pages))
    return notes


def _early_updates(items: list[dict[str, Any]]) -> list[Patch]:
    notes: list[Patch] = []
    for item in items:
        if item.get("feedname") != "steam_updates" or item.get("appid") != 730:
            continue
        match = re.fullmatch(
            r"https?://store.steampowered.com/news/(\d+)/?", item["url"]
        )
        if not match:
            continue
        day = datetime.fromtimestamp(item["date"], UTC)
        body = BeautifulSoup(item["contents"], "lxml").get_text("\n")
        if pages := _pages(_steam_lines(body)):
            url = f"https://store.steampowered.com/oldnews/{match[1]}"
            notes.append((f"CS:GO · {day:%b %d, %Y}", url, pages))
    return notes


async def fetch_batch(
    session: aiohttp.ClientSession, game: str, cursor: str | None
) -> tuple[list[Patch], str | None]:
    appid = _APPS[game]
    if appid == 730 and cursor == "csgo":
        records = await lookup(session, "CS:GO archive", _CSGO)
        try:
            notes = await asyncio.to_thread(_blog, records)
        except (KeyError, ValueError, TypeError, AttributeError):
            raise commands.BadArgument(
                "I couldn't read the CS:GO archive right now."
            ) from None
        if not notes:
            raise commands.BadArgument("I couldn't load the CS:GO archive right now.")
        return notes, "steam_updates"
    if appid == 730 and cursor == "steam_updates":
        # The retired feed contains 72 original HTML posts, March 2012–December 2013.
        data = await lookup(
            session,
            "Steam",
            _STEAM_UPDATES,
            params={
                "appid": appid,
                "feeds": "steam_updates",
                "count": 100,
                "maxlength": 0,
            },
        )
        try:
            notes = await asyncio.to_thread(
                _early_updates, data["appnews"]["newsitems"]
            )
        except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
            raise commands.BadArgument(
                "I couldn't read the Steam archive right now."
            ) from None
        return notes, None

    params: dict[str, int | str] = {
        "appid": appid,
        "count_before": 0,
        "count_after": _BATCH,
        "lang_list": 0,
    }
    if cursor:
        params["gidevent"] = cursor
    data = await lookup(session, "Steam", _EVENTS, params=params)
    if not isinstance(data, dict) or not isinstance(data.get("events"), list):
        raise commands.BadArgument("I couldn't load Steam patch notes right now.")
    return await asyncio.to_thread(_events, appid, data["events"], cursor)


async def fetch_pages(session: aiohttp.ClientSession, game: str, url: str) -> list[str]:
    """Isaac's first Steam announcement points to a developer discussion post."""
    if game != "The Binding of Isaac" or url != _ISAAC_102:
        raise commands.BadArgument("Unknown Steam patch.")
    html = await lookup(session, "Steam", _ISAAC_102, html=True)
    post = BeautifulSoup(html, "lxml").select_one(".forum_op .content")
    if not post:
        raise commands.BadArgument("I couldn't load that Steam post right now.")
    for heading in post.select(".bb_h1"):
        heading.append(":")
    return _pages(_steam_lines(post.get_text("\n")))
