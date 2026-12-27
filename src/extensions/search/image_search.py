from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from io import BytesIO
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from cachetools import TTLCache
from discord.ext import commands
from PIL import Image

from utils.google import google_json
from utils.network import fetch_public_bytes
from utils.types import Keys

_LOG = logging.getLogger("fishie")
_GOOGLE_END = datetime(2027, 1, 1, tzinfo=UTC)
_BRAVE_URL = "https://api.search.brave.com/res/v1/images/search"
_BRAVE_COOLDOWN = TTLCache[str, bool](maxsize=64, ttl=60)
_DOWNLOADS = asyncio.Semaphore(16)
_DECODERS = asyncio.Semaphore(3)
_DDGS_SEARCHES = asyncio.Semaphore(2)
PAGE_LIMIT = 10


@dataclass(slots=True)
class Candidate:
    image: str
    source: str
    title: str
    thumbnail: str = ""


@dataclass(slots=True)
class Result:
    candidate: Candidate
    data: bytes
    extension: str
    url: str


async def _brave(
    session: aiohttp.ClientSession, keys: list[str], query: str, safe: bool
) -> list[dict[str, Any]]:
    available = list(dict.fromkeys(k for k in keys if k and k not in _BRAVE_COOLDOWN))
    random.shuffle(available)
    for key in available:
        async with session.get(
            _BRAVE_URL,
            params={"q": query, "count": 30, "safesearch": "strict" if safe else "off"},
            headers={"Accept": "application/json", "X-Subscription-Token": key},
            allow_redirects=False,
        ) as response:
            if response.status in (401, 403, 429):
                _BRAVE_COOLDOWN[key] = True
                continue
            if response.status != 200:
                return []
            data = await response.json(content_type=None)
            return data.get("results", []) if isinstance(data, dict) else []
    return []


def _duckduckgo(
    query: str, safe: bool, filters: dict[str, str]
) -> list[dict[str, Any]]:
    from ddgs import DDGS

    with DDGS(timeout=3) as client:
        return client.images(
            query,
            backend="duckduckgo",
            safesearch="on" if safe else "off",
            max_results=30,
            size="Large" if filters.get("imgSize") else None,
            color=filters.get("imgDominantColor", "").capitalize() or None,
            type_image=filters.get("fileType") or filters.get("imgColorType"),
        )


def _field(item: object, key: str) -> str:
    value = item.get(key) if isinstance(item, dict) else None
    return value.strip() if isinstance(value, str) else ""


def _candidates(provider: str, items: list[dict[str, Any]]) -> list[Candidate]:
    candidates = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = _field(item, "title") or _field(item, "snippet")
        if provider == "google":
            image = _field(item, "link")
            source = _field(item.get("image"), "contextLink")
            thumbnail = _field(item.get("image"), "thumbnailLink")
        elif provider == "brave":
            image = _field(item.get("properties"), "url")
            source = _field(item, "url")
            thumbnail = _field(item.get("thumbnail"), "src")
        else:
            image = _field(item, "image")
            source = _field(item, "url")
            thumbnail = _field(item, "thumbnail")
        if image:
            candidates.append(Candidate(image, source or image, title, thumbnail))
    return candidates


async def _batches(
    session: aiohttp.ClientSession,
    keys: Keys,
    filters: dict[str, str],
    safe: bool,
) -> AsyncIterator[list[Candidate]]:
    # Only request another page/provider when the previous batch fell short.
    # Google's Custom Search JSON API shuts down on January 1, 2027.
    if datetime.now(UTC) < _GOOGLE_END and keys.get("google") and keys.get("google_id"):
        start = 1
        for _ in range(2):
            try:
                async with asyncio.timeout(4):
                    data = await google_json(
                        session,
                        "https://customsearch.googleapis.com/customsearch/v1",
                        keys=keys["google"],
                        params={
                            **filters,
                            "cx": keys["google_id"],
                            "start": start,
                            "searchType": "image",
                            "num": 10,
                            "safe": "active" if safe else "off",
                        },
                    )
                items = _candidates("google", data.get("items") or [])
                if not items:
                    break
                yield items
                pages = (data.get("queries") or {}).get("nextPage")
                if not pages:
                    break
                start = int(pages[0]["startIndex"])
                if not 11 <= start <= 91:
                    break
            except (
                commands.CommandError,
                aiohttp.ClientError,
                TimeoutError,
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
            ):
                break

    query = filters["q"]
    if site := filters.get("siteSearch"):
        query += f" site:{site}"
    if brave_keys := keys.get("brave_keys"):
        # Brave has no native image type, size or color parameters.
        terms = [query]
        if color := filters.get("imgDominantColor"):
            terms.append(color)
        if filters.get("fileType"):
            terms.append("gif")
        if filters.get("imgColorType"):
            terms.append("transparent background")
        if filters.get("imgSize"):
            terms.append("high resolution")
        try:
            async with asyncio.timeout(4):
                items = await _brave(session, brave_keys, " ".join(terms), safe)
            yield _candidates("brave", items)
        except (aiohttp.ClientError, TimeoutError, ValueError, TypeError):
            pass

    try:
        async with _DDGS_SEARCHES:
            items = await asyncio.to_thread(_duckduckgo, query, safe, filters)
        yield _candidates("ddgs", items)
    except Exception as error:
        # DDGS exceptions may include the user's query. Don't log the message.
        _LOG.info("DDGS image search failed (%s)", type(error).__name__)


def _decode(data: bytes, filters: dict[str, str]) -> str | None:
    # Decode the actual pixels, not just the MIME type or the first few bytes.
    formats = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}
    try:
        with Image.open(BytesIO(data), formats=list(formats)) as image:
            if min(image.size) < 16 or image.width * image.height > 16_000_000:
                return None
            if filters.get("fileType") and image.format != "GIF":
                return None
            if filters.get("imgSize") and max(image.size) < 800:
                return None
            image.load()
            if filters.get("imgColorType") and not image.has_transparency_data:
                return None
            return formats.get(image.format or "")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None


async def _verify(
    session: aiohttp.ClientSession, item: Candidate, filters: dict[str, str]
) -> Result | None:
    if site := filters.get("siteSearch"):
        try:
            host = (urlsplit(item.source).hostname or "").lower().rstrip(".")
        except ValueError:
            return None
        if host != site and not host.endswith("." + site):
            return None

    for url in dict.fromkeys((item.image, item.thumbnail)):
        if not url or len(url) > 4096:
            continue
        try:
            async with _DOWNLOADS, asyncio.timeout(1.8 if url == item.image else 1):
                fetched = await fetch_public_bytes(
                    session,
                    url,
                    max_bytes=4 * 1024**2,
                    max_redirects=3,
                    allowed_content_prefixes=("image/", "application/octet-stream"),
                    headers={"Accept": "image/webp,image/png,image/jpeg,image/gif"},
                )
            async with _DECODERS:
                ext = await asyncio.to_thread(_decode, fetched.data, filters)
            if ext:
                return Result(item, fetched.data, ext, fetched.url)
        except (commands.CommandError, aiohttp.ClientError, ValueError, OSError):
            continue
    return None


class ImageSearch:
    """Publish usable results as they arrive, without delaying page one."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        keys: Keys,
        filters: dict[str, str],
        safe: bool,
    ) -> None:
        self.session = session
        self.keys = keys
        self.filters = filters
        self.safe = safe
        self.entries: list[Result] = []
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._finished = False

    def get_max_pages(self) -> int:
        return len(self.entries) if self._finished else PAGE_LIMIT

    async def prepare_page(self, page: int) -> bool:
        if self._task is None:
            self._task = asyncio.create_task(self._fill(), name="image-search")
        while page >= len(self.entries) and not self._finished:
            self._changed.clear()
            await self._changed.wait()
        return 0 <= page < len(self.entries)

    def close(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
        self._finished = True
        self._changed.set()

    async def _fill(self) -> None:
        seen_urls: set[str] = set()
        seen_images: set[bytes] = set()
        try:
            async with asyncio.timeout(22):
                async for batch in _batches(
                    self.session, self.keys, self.filters, self.safe
                ):
                    pending = iter(batch)

                    async def worker() -> None:
                        for item in pending:
                            if len(self.entries) >= PAGE_LIMIT:
                                return
                            if item.image in seen_urls:
                                continue
                            seen_urls.add(item.image)
                            result = await _verify(self.session, item, self.filters)
                            if len(self.entries) >= PAGE_LIMIT:
                                return
                            if result is None or result.data in seen_images:
                                continue
                            seen_images.add(result.data)
                            self.entries.append(result)
                            self._changed.set()

                    try:
                        async with asyncio.timeout(4), asyncio.TaskGroup() as group:
                            for _ in range(
                                min(5, PAGE_LIMIT - len(self.entries), len(batch))
                            ):
                                group.create_task(worker())
                    except TimeoutError:
                        # Slow hosts must not use up the next provider's budget.
                        pass
                    if len(self.entries) >= PAGE_LIMIT:
                        break
        except TimeoutError:
            pass
        except Exception as error:
            _LOG.warning("Image search stopped (%s)", type(error).__name__)
        finally:
            self._finished = True
            self._changed.set()
