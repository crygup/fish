from __future__ import annotations

import asyncio
import datetime
import html
import math
import os
import random
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from io import BytesIO
from typing import TYPE_CHECKING, Any, Literal, Mapping, cast
from urllib.parse import urljoin, urlparse

import aiohttp
import discord
from bs4 import BeautifulSoup
from cachetools import TTLCache
from discord import app_commands
from discord.ext import commands, tasks
from PIL import Image
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout
from playwright.async_api import async_playwright

from core import Cog
from utils import emojis, to_thread
from utils.converters import LetterboxdConverter
from utils.discovery import label as result_label
from utils.discovery import lookup
from utils.formats import display_url as _movie_safe_url
from utils.network import read_remote_image as _read_remote_image
from utils.paginator import LayoutPager
from utils.paths import FILES_ROOT
from utils.regexes import LBD_URL_RE

from . import letterboxd_import as exports
from . import letterboxd_sync
from .letterboxd_stats import FilmIndex

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context

POSTER_HEIGHT = 300
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_DIMENSION = 8_192
LBD_LOGO = "https://a.ltrbxd.com/logos/letterboxd-decal-dots-pos-rgb-500px.png"
COOKIE_FILE = FILES_ROOT / "cookies" / "letterboxd-cookies.txt"
_POSTER_HOSTS = {"a.ltrbxd.com", "s.ltrbxd.com"}
_BROWSERS = asyncio.Semaphore(2)
_PROFILE_TASKS: dict[str, asyncio.Task[Any]] = {}
_POSTER_LOCKS = [asyncio.Lock() for _ in range(4)]
_POSTER_ROWS = TTLCache[tuple[str, ...], bytes](
    maxsize=16 * 1024 * 1024, getsizeof=len, ttl=600
)
_PUBLIC_PROFILES = TTLCache[
    str, tuple[list[str], list[str], str | None, dict[str, str], str | None, str]
](maxsize=100, ttl=120)
_PROFILE_EMBED = "https://embed.letterboxd.com"
_PROFILE_READER = "https://r.jina.ai/https://letterboxd.com/"
FILMS_PAGE_SIZE = 50
FILMS_CACHE_SECONDS = 15 * 60
_PROFILE_INPUT = "Letterboxd username, profile link, or @user."
_WATCHLIST_PAGES = TTLCache[tuple[str, int], tuple[int, list[str]]](maxsize=400, ttl=FILMS_CACHE_SECONDS)
_MOVIE_EMOJIS = {
    "IMDb": emojis.imdb,
    "Letterboxd": emojis.letterboxd,
    "Rotten Tomatoes": emojis.rottentomatoes,
    "Metacritic": emojis.metacritic,
}
_MOVIE_PAGES = TTLCache[str, dict[str, str]](maxsize=1024, ttl=86400)
_LETTERBOXD_RATINGS = TTLCache[str, tuple[str, str] | None](maxsize=1024, ttl=1800)


def _poster_url(value: str) -> str | None:
    url = html.unescape(value).strip()
    if url.startswith("//"):
        url = f"https:{url}"
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if (
        parsed.scheme not in {"https", "http"}
        or parsed.netloc.lower() not in _POSTER_HOSTS
        or "empty-poster" in parsed.path
    ):
        return None
    return parsed._replace(scheme="https").geturl()


def _films_diary_suffix(page_number: int) -> str:
    """Return Letterboxd's public diary path for a one-based page number."""
    return "/diary/" if page_number <= 1 else f"/diary/films/page/{page_number}/"


@dataclass(slots=True)
class _DiaryFilm:
    """The small amount of diary data needed to render one film page."""

    title: str
    film_url: str
    diary_url: str | None = None
    watched_date: str | None = None
    rewatch: bool = False
    review_url: str | None = None
    year: str | None = None
    rating: str | None = None
    poster_url: str | None = None
    omdb: dict[str, Any] | None = None
    review_text: str | None = None
    omdb_loaded: bool = False
    review_loaded: bool = False

    @classmethod
    def from_viewing(
        cls, viewing: str, entry: dict[str, Any], review: str | None = None
    ) -> _DiaryFilm:
        return cls(
            title=entry["title"],
            film_url=entry["url"],
            year=entry.get("year"),
            watched_date=entry.get("watched"),
            rewatch=entry.get("rewatch", False),
            rating=entry.get("rating"),
            poster_url=entry.get("poster"),
            review_text=review,
            omdb_loaded=viewing.startswith("private:"),
        )


@dataclass(slots=True)
class _FilmsCache:
    """Cached Letterboxd pages, with one Discord page per diary entry."""

    username: str
    total: int
    page_size: int = FILMS_PAGE_SIZE
    pages: dict[int, list[_DiaryFilm]] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def page_count(self) -> int:
        """Number of one-film pages exposed by the Discord paginator."""
        return max(0, self.total)

    @property
    def diary_page_count(self) -> int:
        """Number of Letterboxd pages needed to hold the cached diary."""
        return max(1, math.ceil(self.total / self.page_size)) if self.total else 0


def _films_page_for_index(index: int, page_size: int = FILMS_PAGE_SIZE) -> int:
    """Return the one-based Letterboxd diary page containing a zero-based film."""
    if page_size <= 0:
        raise ValueError("page_size must be positive")
    return max(0, index) // page_size + 1


def _films_url_is_rewatch(value: object) -> bool:
    """Recognize Letterboxd's numbered film links for rewatch diary entries.

    Some diary renderings do not expose the rewatch cell or its icon.  In
    those renderings Letterboxd appends a positive diary occurrence number to
    the film URL (for example ``/film/foo/1/``).  An unnumbered film URL is
    still the normal first-watch form.
    """
    if not isinstance(value, str) or not value.strip():
        return False
    path = urlparse(value.strip()).path.rstrip("/")
    match = re.search(r"/film/[^/]+/(\d+)$", path, re.IGNORECASE)
    if match is None:
        return False
    try:
        return int(match.group(1)) >= 1
    except ValueError:
        return False


def _films_parse_diary_row(data: Mapping[str, object]) -> _DiaryFilm:
    """Build a diary entry from normalized values extracted by Playwright."""
    title = str(data.get("title") or "Untitled film").strip() or "Untitled film"
    film_url = str(data.get("film_url") or "").strip()
    watched_date = str(data.get("watched_date") or "").strip() or None
    # The diary table often renders only ``Apr 2025`` in the calendar cell.
    # Prefer its day-link (``/diary/for/YYYY/MM/DD/``) whenever the text is not
    # a complete date so we do not silently lose the watched date.
    if watched_date is not None and _films_date(watched_date) is None:
        watched_date = None
    if watched_date is None:
        date_href = str(data.get("date_href") or "")
        date_match = re.search(
            r"/(?:for/)?(\d{4})/(\d{1,2})/(\d{1,2})/?(?:$|[?#])",
            date_href,
        )
        if date_match:
            watched_date = "-".join(date_match.groups())
    rewatch_value = data.get("rewatch")
    rewatch_text = str(rewatch_value or "").strip().casefold()
    rewatch = (
        rewatch_value
        if isinstance(rewatch_value, bool)
        else bool(
            rewatch_text in {"1", "true", "yes", "y", "rewatched"}
            or re.search(
                r"rewatch\s*[:\-]?\s*(?:1|true|yes)\b",
                rewatch_text,
            )
            or re.search(
                r"(?:seen|watched)\s+(?:this\s+)?(?:film|movie)\s+before",
                rewatch_text,
            )
        )
    )
    if rewatch_value is None:
        rewatch = _films_url_is_rewatch(film_url)
    return _DiaryFilm(
        title=title,
        film_url=film_url,
        diary_url=str(data.get("diary_url") or "").strip() or None,
        watched_date=watched_date,
        rewatch=rewatch,
        review_url=str(data.get("review_url") or "").strip() or None,
        year=str(data.get("year") or "").strip() or None,
        rating=str(data.get("rating") or "").strip() or None,
        poster_url=str(data.get("poster_url") or "").strip() or None,
    )


def _films_omdb_title(title: str) -> str:
    """Normalize Letterboxd display text before sending it to OMDb."""
    value = html.unescape(str(title or "")).strip()
    # The text mirror can leave markdown formatting around a film link.  OMDb
    # should receive only the visible title, never the URL or emphasis marks.
    value = re.sub(r"\[([^\]]+)\]\(https?://[^)]+\)", r"\1", value)
    value = re.sub(r"[*_~`]", "", value).strip()
    # Letterboxd occasionally includes the release year in the display title,
    # while OMDb accepts that year separately through the ``y`` parameter.
    value = re.sub(r"\s*\((?:18|19|20)\d{2}\)\s*$", "", value).strip()
    return value or str(title or "Untitled film").strip()


def _movie_text(value: object, limit: int = 1_500) -> str:
    """Escape OMDb text before putting it into a Components V2 view."""
    text = html.unescape(str(value or "")).strip()
    text = discord.utils.escape_mentions(discord.utils.escape_markdown(text))
    text = re.sub(r"\n{3,}", "\n\n", text)
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0].rstrip() + "…"
    return text


def _movie_available(value: object) -> str | None:
    text = html.unescape(str(value or "")).strip()
    return text if text and text.casefold() != "n/a" else None


def _movie_runtime(value: object) -> str | None:
    """Keep the runtime compact enough for the release line."""
    runtime = _movie_available(value)
    if runtime is None:
        return None
    match = re.fullmatch(r"(\d+)\s*(?:minutes?|mins?|m)", runtime, re.IGNORECASE)
    if match is None:
        return runtime
    hours, minutes = divmod(int(match.group(1)), 60)
    if not hours:
        return f"{minutes}m" if minutes else None
    return f"{hours}h {minutes}m" if minutes else f"{hours}h"


def _movie_release_date(value: object) -> datetime.date | None:
    release_date = _movie_available(value)
    if not release_date:
        return None
    for date_format in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
        try:
            parsed = datetime.datetime.strptime(release_date, date_format)
        except ValueError:
            continue
        return parsed.date()
    return None


def _movie_footer(data: dict[str, Any]) -> str:
    # A release is a calendar date, not an instant in the viewer's time zone.
    date = None
    if day := _movie_release_date(data.get("Released")):
        date = f"{day:%B} {day.day}, {day.year}"
    elif year := re.match(r"\d{4}", str(data.get("Year", ""))):
        date = year[0]
    parts = (
        date,
        _movie_runtime(data.get("Runtime")),
        _movie_available(data.get("Rated")),
    )
    return " · ".join(_movie_text(part, 45) for part in parts if part)


async def _movie_pages(session: aiohttp.ClientSession, imdb_id: str) -> dict[str, str]:
    """Resolve site-specific paths by IMDb ID, never by guessing a title slug."""
    if not re.fullmatch(r"tt\d+", imdb_id):
        return {}
    if imdb_id in _MOVIE_PAGES:
        return _MOVIE_PAGES[imdb_id]
    query = (
        'SELECT ?rt ?mc ?lb WHERE { ?item wdt:P345 "' + imdb_id + '" . '
        "OPTIONAL { ?item wdt:P1258 ?rt } OPTIONAL { ?item wdt:P1712 ?mc } "
        "OPTIONAL { ?item wdt:P6127 ?lb } } LIMIT 4"
    )
    try:
        async with asyncio.timeout(2):
            data = await lookup(
                session,
                "Wikidata",
                "https://query.wikidata.org/sparql",
                params={"query": query, "format": "json"},
            )
        rows = data["results"]["bindings"]
        if not isinstance(rows, list):
            return {}
    except (commands.BadArgument, TimeoutError, KeyError, TypeError):
        return {}

    pages = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key, pattern, site, base in (
            (
                "rt",
                r"(?:m|tv)/[\w-]+",
                "Rotten Tomatoes",
                "https://www.rottentomatoes.com/",
            ),
            ("mc", r"(?:movie|tv)/[\w-]+", "Metacritic", "https://www.metacritic.com/"),
            ("lb", r"[\w-]+", "Letterboxd", "https://letterboxd.com/film/"),
        ):
            field = row.get(key)
            path = field.get("value") if isinstance(field, dict) else None
            if isinstance(path, str) and re.fullmatch(pattern, path, re.ASCII):
                pages.setdefault(site, base + path + ("" if key == "rt" else "/"))
    _MOVIE_PAGES[imdb_id] = pages
    return pages


async def _letterboxd_rating(
    session: aiohttp.ClientSession, imdb_id: str, film_url: str | None
) -> tuple[str, str] | None:
    """Get the public average and film page for a movie or listed series."""
    if not re.fullmatch(r"tt\d+", imdb_id):
        return None
    url = film_url or f"https://letterboxd.com/imdb/{imdb_id}"
    if url in _LETTERBOXD_RATINGS:
        return _LETTERBOXD_RATINGS[url]

    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=2)) as response:
            if response.status in (403, 404):
                _LETTERBOXD_RATINGS[url] = None
                return None
            page = str(response.url)
            if response.status != 200 or not re.fullmatch(
                r"https://letterboxd\.com/film/[\w-]+/?", page, re.ASCII
            ):
                return None
            # The average is in the page head. Don't fetch reviews or user ratings.
            head = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                head.extend(chunk)
                if len(head) >= 16384 or b"</head>" in head:
                    break
    except (aiohttp.ClientError, TimeoutError):
        return None

    soup = BeautifulSoup(head.decode("utf-8", "replace"), "html.parser")
    meta = soup.find("meta", attrs={"name": "twitter:data2"})
    value = str(meta.get("content", "")) if meta else ""
    match = re.fullmatch(r"(\d(?:\.\d+)?) out of 5", value.strip())
    result = None
    if match and 0 < (average := float(match[1])) <= 5:
        result = page, f"{average:.2f}"
    _LETTERBOXD_RATINGS[url] = result
    return result


def _movie_buttons(
    data: dict[str, Any], pages: dict[str, str]
) -> list[discord.ui.Button]:
    links = pages.copy()
    imdb_id = str(data.get("imdbID", ""))
    if re.fullmatch(r"tt\d+", imdb_id):
        links["IMDb"] = f"https://www.imdb.com/title/{imdb_id}/"
    tomatoes = _movie_available(data.get("tomatoURL"))
    if tomatoes and re.fullmatch(
        r"https?://(?:www\.)?rottentomatoes\.com/(?:m|tv)/[\w-]+/?", tomatoes
    ):
        links.setdefault("Rotten Tomatoes", tomatoes.replace("http://", "https://"))

    scores = {}
    ratings = data.get("Ratings")
    for rating in ratings if isinstance(ratings, list) else ():
        if not isinstance(rating, dict):
            continue
        site = _movie_available(rating.get("Source"))
        if site == "Internet Movie Database":
            site = "IMDb"
        value = _movie_available(rating.get("Value"))
        if site in _MOVIE_EMOJIS and value:
            scores[site] = value
    for site, key, scale in (
        ("IMDb", "imdbRating", 10),
        ("Letterboxd", "letterboxdRating", 5),
        ("Metacritic", "Metascore", 100),
    ):
        if value := _movie_available(data.get(key)):
            scores.setdefault(site, f"{value}/{scale}")

    return [
        discord.ui.Button(label=scores[site][:30], emoji=emoji, url=links[site])
        for site, emoji in _MOVIE_EMOJIS.items()
        if site in scores and site in links
    ]


def _films_date(value: object) -> datetime.date | None:
    """A diary day is a calendar date, not a localizable instant."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        for date_format in (
            "%Y-%m-%d",
            "%d %b %Y",
            "%d %B %Y",
            "%B %d, %Y",
            "%b %d, %Y",
        ):
            try:
                parsed = datetime.datetime.strptime(text, date_format)
                break
            except ValueError:
                continue
        else:
            return None
    return parsed.date()


def _film_footer(page: int, total: int, caption: str) -> discord.ui.TextDisplay:
    position = f"Page {page + 1:,}/{total:,} · " if total > 1 else ""
    return discord.ui.TextDisplay(f"-# {position}{caption}")


def _review_excerpt(text: str | None, limit: int = 120) -> str:
    if not text or text.startswith(letterboxd_sync.SPOILER_NOTICE):
        return ""
    return _movie_text(" ".join(text.split()), limit)


def _viewing_card(
    entry: _DiaryFilm,
    username: str,
    section: Literal["diary", "reviews"],
    page: int,
    total: int,
    text: str,
) -> list[discord.ui.Item[Any]]:
    metadata = entry.omdb or {}
    title = result_label(entry.title, 180)
    year = entry.year or _movie_available(metadata.get("Year"))
    if year and not title.endswith(f"({year})"):
        title += f" ({result_label(year, 12)})"
    if url := _movie_safe_url(entry.film_url):
        title = f"[{title}]({url})"
    lines = [f"### {title}"]
    details = [_movie_text(entry.rating, 40)] if entry.rating else []
    if watched := _films_date(entry.watched_date):
        action = "Rewatched" if entry.rewatch else "Watched"
        details.append(f"{action} {watched:%b} {watched.day}, {watched.year}")
    elif entry.rewatch:
        details.append("Rewatch")
    if details:
        lines.append(" · ".join(details))
    if text:
        lines.append("\n" + text)
    body = discord.ui.TextDisplay("\n".join(lines))
    poster = _movie_safe_url(metadata.get("Poster")) or _movie_safe_url(entry.poster_url)
    caption = f"[{result_label(username)}’s {section}](https://letterboxd.com/{username}/{section}/)"
    return [
        discord.ui.Section(body, accessory=discord.ui.Thumbnail(poster)) if poster else body,
        discord.ui.Separator(),
        _film_footer(page, total, caption),
    ]


def _watchlist_page(html: str) -> tuple[int, list[str]]:
    dom = BeautifulSoup(html, "html.parser")
    heading = dom.select_one(".section-heading")
    match = (
        re.search(
            r"([\d,]+)\s+(?:titles?|films?)", heading.get_text(" ", strip=True), re.I
        )
        if heading
        else None
    )
    rows = []
    for poster in dom.select(
        "li.griditem [data-item-link], li.poster-container [data-film-slug]"
    ):
        path = str(
            poster.get("data-item-link") or f"/film/{poster.get('data-film-slug')}/"
        )
        if not re.fullmatch(r"/film/[\w-]+/?", path):
            continue
        image = poster.select_one("img")
        title = (
            poster.get("data-item-full-display-name")
            or poster.get("data-item-name")
            or (image and image.get("alt"))
        )
        if title:
            rows.append(f"[{result_label(title,95)}](https://letterboxd.com{path})")
    total = int(match[1].replace(",", "")) if match else len(rows)
    return total, rows


class WatchlistPages:
    """Load one Letterboxd grid only when entering its part of the list."""

    def __init__(self, ctx: Context, username: str, saved=None):
        self.ctx = ctx
        self.username = username
        self.url = f"https://letterboxd.com/{username}/watchlist/"
        self.total = 0
        self.grid_size = 28
        self.pages: dict[int, list[str]] = {}
        self.page_size = 7
        if saved is not None:
            self.total = len(saved)
            self.grid_size = max(1, self.total)
            self.pages[0] = [
                f"[{result_label(title,95)}](https://letterboxd.com/film/{slug}/)"
                if slug else result_label(title,95)
                for slug, title in saved
            ]

    async def prepare_page(self, page_number: int) -> bool:
        first = page_number * self.page_size
        if self.pages and first >= self.total:
            return False
        grid, offset = divmod(first, self.grid_size)
        if grid not in self.pages:
            url = self.url + (f"page/{grid+1}/" if grid else "")
            key = self.username.casefold(), grid
            page = _WATCHLIST_PAGES.get(key)
            if page is None:
                body = await lookup(self.ctx.session, "Letterboxd", url, html=True)
                page = await asyncio.to_thread(_watchlist_page, body)
                if page[1]:
                    _WATCHLIST_PAGES[key] = page
            total, rows = page
            if not rows:
                return False
            if not grid:
                self.total = max(total, len(rows))
                self.grid_size = len(rows)
                self.page_size = (
                    next(n for n in (7, 8, 6, 5, 4, 3, 2, 1) if self.grid_size % n == 0)
                    if self.total > len(rows)
                    else 7
                )
            self.pages[grid] = rows
        return offset < len(self.pages[grid])

    def get_max_pages(self) -> int:
        return math.ceil(self.total / self.page_size)

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        first = page_number * self.page_size
        grid, offset = divmod(first, self.grid_size)
        rows = self.pages[grid][offset : offset + self.page_size]
        return [
            discord.ui.TextDisplay(f"### [{result_label(self.username)}’s watchlist]({self.url})"),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "\n".join(f"{n:,}. {row}" for n, row in enumerate(rows, first + 1))
            ),
            discord.ui.Separator(),
            _film_footer(
                page_number, self.get_max_pages(),
                f"{self.total:,} film{'s' if self.total != 1 else ''}",
            ),
        ]


class LetterboxdReviewPages:
    """One review per Discord page, backed by a snapshot or lazy public pages."""

    def __init__(self, cog: Letterboxd, session, user: str, entries):
        self.cog = cog
        self.index = cog._film_index()
        self.session = session
        self.user = user
        self.entries = letterboxd_sync.by_watch_date(entries or ())
        self.total = len(self.entries)
        self.public = (
            letterboxd_sync.public_review_batches(self.index, session, user)
            if entries is None
            else None
        )
        self.lock = asyncio.Lock()
        self.pages: dict[int, dict[str, Any]] = {}

    def get_max_pages(self) -> int:
        return self.total

    async def prepare_page(self, page_number: int) -> bool:
        async with self.lock:
            if page_number in self.pages:
                return True
            if self.total and page_number >= self.total:
                return False
            while self.public is not None and page_number >= len(self.entries):
                batch = await anext(self.public, None)
                if batch is None:
                    self.public = None
                    break
                self.total, rows = batch
                self.entries.extend(rows)
                if page_number >= self.total:
                    return False
            if not 0 <= page_number < len(self.entries):
                return False
            key, entry = self.entries[page_number]
            row = dict(entry)
            if slug := entry.get("slug"):
                detail = await letterboxd_sync.review_detail(
                    self.index, self.session, self.user, key, entry
                )
                if detail:
                    text, poster = detail
                    body, spoiler = letterboxd_sync.review_body(text)
                    if body:
                        if spoiler or letterboxd_sync.review_body(entry)[1]:
                            row["spoiler_review"] = body
                        else:
                            row["review"] = body
                    row["poster"] = _poster_url(poster or "")
                if not row.get("poster"):
                    row["poster"] = await self.cog._film_poster(
                        self.session, f"/film/{slug}/"
                    )
            self.pages[page_number] = row
            return True

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        entry = self.pages[page_number]
        text, spoiler = letterboxd_sync.review_body(entry)
        body = _movie_text(text, 2_500)
        if spoiler and body:
            body = "||" + body.replace("||", "｜｜") + "||"
        if not body and (url := _movie_safe_url(entry.get("url"))):
            body = f"[Read review]({url})"
        viewing, _ = self.entries[page_number]
        film = _DiaryFilm.from_viewing(viewing, entry)
        if not letterboxd_sync.review_date(entry):
            film.watched_date = None
        return _viewing_card(
            film,
            self.user,
            "reviews",
            page_number,
            self.total,
            body,
        )


class Letterboxd(Cog):
    emoji = discord.PartialEmoji(name="\U0001f3ac")
    BASE = "https://letterboxd.com"
    _profile_retry_at = 0.0
    _letterboxd_films_cache: TTLCache[str, _FilmsCache]

    async def cog_load(self):
        if not self.bot.is_legacy_bot:
            self._sync_links.start()

    async def cog_unload(self):
        self._sync_links.cancel()

    @tasks.loop(seconds=15)
    async def _sync_links(self):
        if not self.bot.is_ready():
            return
        try:
            await letterboxd_sync.sync_pending(self)
        except Exception:
            self.bot.logger.exception("Letterboxd profile sync failed")

    def _film_index(self) -> FilmIndex:
        if not hasattr(self, "_letterboxd_index"):
            self._letterboxd_index = FilmIndex(snapshot=self._saved)
        return self._letterboxd_index

    async def _saved(self, username, *sections):
        return await letterboxd_sync.refresh(self, None, username, sections=sections)

    def _films_caches(self) -> TTLCache[str, _FilmsCache]:
        """Create the in-process diary cache lazily for the combined Search cog."""
        caches = getattr(self, "_letterboxd_films_cache", None)
        if caches is None:
            caches = TTLCache[str, _FilmsCache](maxsize=128, ttl=FILMS_CACHE_SECONDS)
            self._letterboxd_films_cache = caches
        return caches

    @staticmethod
    async def _resolve_letterboxd_username(ctx: Context, value: object) -> str:
        if isinstance(value, str):
            value = value.strip()
            if match := LBD_URL_RE.fullmatch(value.rstrip("/")):
                value = match.group(1)
        return await LetterboxdConverter().convert(ctx, cast(Any, value))

    @commands.hybrid_command(name="watchlist")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(username=_PROFILE_INPUT)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def watchlist(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ) -> None:
        """Browse a Letterboxd watchlist."""
        async with ctx.typing():
            if isinstance(username, str):
                username = re.sub(r"/watchlist/?$", "", username.strip(), flags=re.I)
            resolved = await self._resolve_letterboxd_username(ctx, username)
            if not re.fullmatch(r"[\w-]{2,30}", resolved):
                raise commands.BadArgument(
                    "Provide a Letterboxd username or profile link."
                )
            saved = await self._saved(resolved, "watchlist")
            saved = await exports.personal(ctx, resolved, saved, "watchlist") or saved
            pages = WatchlistPages(ctx, resolved, saved.get("watchlist") if saved else None)
            if not await pages.prepare_page(0):
                raise commands.BadArgument(
                    "This watchlist is empty or private."
                )
            await LayoutPager(pages, ctx=ctx).start()

    @commands.hybrid_command(name="reviews")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(username=_PROFILE_INPUT)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def reviews(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ) -> None:
        """Read Letterboxd reviews by watch date."""
        async with ctx.typing():
            if isinstance(username, str):
                username = re.sub(r"/reviews/?$", "", username.strip(), flags=re.I)
            user = (await self._resolve_letterboxd_username(ctx, username)).casefold()
            saved = await self._saved(user, "reviews")
            snapshot = await exports.personal(ctx, user, saved, "reviews") or saved
            # A large profile may exceed the full sync limit. A missing section
            # can still be browsed on demand; an empty one is authoritative.
            entries = snapshot.get("reviews") if snapshot is not None else None
            pages = LetterboxdReviewPages(self, ctx.session, user, entries)
            if not await pages.prepare_page(0):
                raise commands.BadArgument(
                    f"No reviews found for **{result_label(user)}**."
                )
            await LayoutPager(pages, ctx=ctx).start()

    @commands.hybrid_group(
        name="films",
        aliases=("movies",),
        fallback="list",
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(username=_PROFILE_INPUT)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def films(
        self,
        ctx: Context,
        username: str = commands.param(
            default=commands.Author,
            description=_PROFILE_INPUT,
        ),
    ) -> None:
        """Browse a Letterboxd diary."""
        async with ctx.typing():
            resolved = await self._resolve_letterboxd_username(ctx, username)
            cache = await self._films_cache_for(ctx, resolved)
            source = FilmsPageSource(self, ctx, cache)
            view = LayoutPager(
                source,
                ctx=ctx,
                accent_color=self.bot.embedcolor,
                timeout=600,
            )
            await view.start()

    def _clear_letterboxd_cache(self, key: str, changed: set[str]):
        if changed & {"diary", "reviews"}:
            self._films_caches().pop(key, None)
        if changed & {"profile", "diary", "films"}:
            _PUBLIC_PROFILES.pop(key, None)
            getattr(self, "_last_profiles", {}).pop(key, None)
        if "reviews" in changed and "profile" not in changed:
            getattr(self, "_profile_reviews", {}).pop(key, None)
        if "watchlist" in changed:
            for page in list(_WATCHLIST_PAGES):
                if page[0] == key:
                    _WATCHLIST_PAGES.pop(page, None)

    @films.command(name="update", aliases=("refresh",))
    @commands.cooldown(1, 60, commands.BucketType.user)
    @app_commands.describe(username="Your linked Letterboxd account.")
    async def films_update(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ) -> None:
        """Refresh your Letterboxd profile once a day."""
        resolved = await self._resolve_letterboxd_username(ctx, username)
        async with ctx.typing():
            complete = await letterboxd_sync.refresh(self, ctx.author.id, resolved, manual=True)
        await ctx.send(
            "Letterboxd profile updated." if complete else
            "Partially updated. I’ll retry the rest later.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _films_cache_for(self, ctx: Context, username: str) -> _FilmsCache:
        key = username.casefold()
        snapshot = await self._saved(username, "diary", "reviews")
        private = await exports.personal(ctx, username, snapshot, "diary")
        snapshot = private or snapshot
        cache = None if private else self._films_caches().get(key)
        if cache is not None:
            return cache

        if snapshot and "diary" in snapshot:
            reviews = dict(snapshot.get("reviews", []))
            diary = snapshot["diary"]
            cache = _FilmsCache(username, len(diary))
            for start in range(0, len(diary), cache.page_size):
                cache.pages[start // cache.page_size + 1] = [
                    _DiaryFilm.from_viewing(
                        viewing, entry, reviews.get(viewing, {}).get("review")
                    )
                    for viewing, entry in diary[start : start + cache.page_size]
                ]
        else:
            cache = _FilmsCache(username, 0)
            total, entries = await self._scrape_diary_page(ctx, cache, 1)
            cache.total = max(total, len(entries))
            cache.page_size = len(entries) or FILMS_PAGE_SIZE
            cache.pages[1] = entries
        if not cache.pages.get(1):
            raise commands.BadArgument(
                f"No diary entries found for **{result_label(username)}**."
            )
        if not private:
            self._films_caches()[key] = cache
        return cache

    async def _films_prepare_page(
        self, ctx: Context, cache: _FilmsCache, page_number: int
    ) -> bool:
        """Load one diary page and the requested film's remote metadata."""
        if not 0 <= page_number < cache.total:
            return False
        diary_page = _films_page_for_index(page_number, cache.page_size)
        async with cache.lock:
            if diary_page not in cache.pages:
                total, entries = await self._scrape_diary_page(ctx, cache, diary_page)
                if not entries:
                    return False
                cache.pages[diary_page] = entries
                end = (diary_page - 1) * cache.page_size + len(entries)
                if len(entries) < cache.page_size:
                    cache.total = end
                elif total > end:
                    cache.total = total
            entries = cache.pages[diary_page]
            offset = page_number % cache.page_size
            if offset >= len(entries):
                return False
            entry = entries[offset]
            if not entry.omdb_loaded:
                entry.omdb = await self._films_fetch_omdb(entry)
                entry.omdb_loaded = True
            if entry.review_url and not entry.review_loaded:
                entry.review_text = await self._films_fetch_review(entry.review_url)
                entry.review_loaded = True
        return True

    async def _scrape_diary_page(
        self,
        ctx: Context,
        cache: _FilmsCache,
        page_number: int,
    ) -> tuple[int, list[_DiaryFilm]]:
        username = cache.username
        try:
            rows, total, pages = await letterboxd_sync._section_page(
                self._film_index(), ctx.session, username.casefold(), "diary", page_number
            )
        except (commands.BadArgument, ValueError):
            pass
        else:
            entries = [
                _DiaryFilm.from_viewing(viewing, entry)
                for viewing, entry in rows.items()
            ]
            if total is None and page_number == 1 and pages > 1:
                # Navigation counts grids, not viewings. Count only the last
                # grid to make Previous from the first film wrap correctly.
                try:
                    last, _, _ = await letterboxd_sync._section_page(
                        self._film_index(), ctx.session, username.casefold(), "diary", pages
                    )
                except (commands.BadArgument, ValueError):
                    last = {}
                if last:
                    cache.pages[pages] = [
                        _DiaryFilm.from_viewing(viewing, entry)
                        for viewing, entry in last.items()
                    ]
                total = (pages - 1) * len(entries) + (len(last) or len(entries))
            if total is None:
                total = (page_number - 1) * cache.page_size + len(entries)
            return total, entries

        url = f"{self.BASE}/{username}{_films_diary_suffix(page_number)}"
        result = await self._scrape_diary_route(ctx, username, page_number, url)
        # Release Chromium and its slot before trying the alternate route.
        alternate = f"{self.BASE}/{username}/films/diary/page/{page_number}/"
        if not result[1] and page_number > 1 and alternate != url:
            return await self._scrape_diary_route(ctx, username, page_number, alternate)
        return result

    async def _scrape_diary_route(
        self, ctx: Context, username: str, page_number: int, url: str
    ) -> tuple[int, list[_DiaryFilm]]:
        async with _BROWSERS, async_playwright() as pw:
            browser = None
            try:
                browser = await pw.chromium.launch(
                    headless=True,
                    args=("--disable-blink-features=AutomationControlled",),
                )
                context = await browser.new_context(
                    user_agent=(
                        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
                    ),
                    locale="en-US",
                )
                if os.path.isfile(COOKIE_FILE):
                    await self._load_cookies(context, COOKIE_FILE)
                page = await context.new_page()
                await page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                await page.wait_for_selector("body", timeout=15_000)
                body_text = await page.locator("body").inner_text()
                pagination_text: list[str] = []
                pagination_pages: list[int] = []
                for selector in (
                    ".pagination",
                    ".paginate-pages",
                    "nav.pagination",
                ):
                    pagination_text.extend(
                        await page.locator(selector).all_inner_texts()
                    )
                for href in await page.locator(
                    'a[href*="/diary/films/page/"], '
                    'a[href*="/diary/page/"], '
                    'a[href*="/films/diary/page/"]'
                ).evaluate_all(
                    "links => links.map(link => link.getAttribute('href') || '')"
                ):
                    match = re.search(
                        r"/(?:diary/films|diary|films/diary)/page/(\d+)/",
                        str(href),
                    )
                    if match:
                        pagination_pages.append(int(match.group(1)))
                if pagination_text:
                    body_text += "\n" + "\n".join(pagination_text)
                if self._letterboxd_challenge(body_text, await page.title()):
                    reader_result = await self._scrape_diary_reader_routes(
                        ctx.session, username, page_number
                    )
                    return reader_result
                if await page.query_selector(".error-message"):
                    raise commands.BadArgument(
                        f"No Letterboxd user found for **{username}**."
                    )
                rows = await page.locator(
                    "tr.diary-entry-row, li.diary-entry-row, div.diary-entry-row, "
                    "table.diary-table tbody tr, table.diary-table tr"
                ).all()
                entries: list[_DiaryFilm] = []
                for row in rows:
                    raw = await row.evaluate("""
                        row => {
                          const links = [...row.querySelectorAll('a[href]')];
                          const film = row.querySelector('.primaryname a[href]') || links.find(a => {
                            const href = a.getAttribute('href') || '';
                            return href.includes('/film/') && !href.includes('/diary/');
                          });
                          const time = row.querySelector('time');
                          const dateCell = row.querySelector(
                            '.td-calendar, .td-day, [class*="date"]'
                          );
                          const dateLink = row.querySelector(
                            '.daydate, .td-calendar a[href*="/for/"], a[href*="/diary/for/"]'
                          );
                          const ratingNode = row.querySelector(
                            '.td-rating, .rating, [data-rating], [class*="rating"]'
                          );
                          const ratingIcon = row.querySelector(
                            '.td-rating svg[aria-label], .td-rating [aria-label], svg[aria-label]'
                          );
                          const poster = row.querySelector(
                            'img[src], img[data-src], img[data-original], source[srcset]'
                          );
                          const posterSrcset = poster?.getAttribute('srcset') ||
                            poster?.getAttribute('data-srcset') || '';
                          let posterUrl =
                            poster?.getAttribute('data-src') ||
                            poster?.getAttribute('data-original') ||
                            poster?.getAttribute('src') ||
                            posterSrcset.split(',').pop()?.trim().split(/\\s+/)[0] || '';
                          if (posterUrl.includes('empty-poster')) posterUrl = '';
                          const posterComponent = row.querySelector(
                            'div.react-component[data-postered-identifier], [data-postered-identifier]'
                          );
                          const posterIdentifier =
                            posterComponent?.getAttribute('data-postered-identifier') || '';
                          const posterFilmId =
                            (posterIdentifier.match(/\\"uid\\":\\"film:(\\d+)\\"/) || [])[1] || '';
                          const posterSlug =
                            posterComponent?.getAttribute('data-item-slug') || '';
                          if (!posterUrl && posterFilmId && posterSlug) {
                            const posterPath = posterFilmId.split('').join('/');
                            const posterName = posterSlug.replace(/-\\d{4}$/, '-');
                            posterUrl = `https://a.ltrbxd.com/resized/film-poster/${posterPath}/${posterFilmId}-${posterName}-0-300-0-450-crop.jpg`;
                          }
                          const review = links.find(a => {
                            const href = a.getAttribute('href') || '';
                            return href.includes('/diary/entry/') ||
                                   href.includes('/review/');
                          });
                          const rewatchCell = row.querySelector('.col-rewatch, .td-rewatch');
                          // The icon is meaningful only inside Letterboxd's
                          // dedicated rewatch column.  Generic controls can
                          // also use the ``icon-rewatch`` class elsewhere in
                          // the row, so do not treat those as a positive mark.
                          const rewatchCellIcon = !!rewatchCell?.querySelector(
                            '.icon-rewatch'
                          );
                          const rewatchNodes = Array.from(row.querySelectorAll(
                            '[data-rewatch], ' +
                            '[aria-label*="rewatch" i], [title*="rewatch" i], ' +
                            '[aria-label*="seen this" i], [title*="seen this" i]'
                          )).filter(node => node !== rewatchCell);
                          const rewatchValues = [
                            row.getAttribute('data-rewatch'),
                            rewatchCell?.getAttribute('data-rewatch'),
                            ...rewatchNodes.map(node =>
                              node.getAttribute('data-rewatch')
                            )
                          ];
                          const rewatchStateNodes = [
                            ...(rewatchCell ? Array.from(rewatchCell.querySelectorAll(
                              'input[type="checkbox"], [role="checkbox"], ' +
                              '[aria-checked], [aria-pressed], [data-rewatch], ' +
                              '[data-checked], [data-selected]'
                            )) : []),
                            ...rewatchNodes.filter(node =>
                              ['data-rewatch', 'aria-checked', 'aria-pressed',
                               'data-checked', 'data-selected'].some(attribute =>
                                node.hasAttribute(attribute)
                              )
                            )
                          ];
                          const rewatchActive = rewatchStateNodes.some(node => {
                            const states = [
                              node.getAttribute('aria-checked'),
                              node.getAttribute('aria-pressed'),
                              node.getAttribute('data-checked'),
                              node.getAttribute('data-selected')
                            ].filter(Boolean);
                            return node.checked === true ||
                              states.some(state =>
                                /^(?:true|1|yes|active|selected|checked)$/i.test(state)
                              );
                          });
                          const rewatchMarker = rewatchNodes.find(node => {
                            const classes = typeof node.className === 'string'
                              ? node.className
                              : '';
                            const label = [
                              node.getAttribute('aria-label'),
                              node.getAttribute('title'),
                              node.getAttribute('alt'),
                              node.textContent
                            ].filter(Boolean).join(' ');
                            return /^(?:1|true|yes)$/i.test(
                              node.getAttribute('data-rewatch') || ''
                            ) || /(?:^|\\s)(?:rewatched|(?:is|has|selected)[-_]?rewatch)(?:$|\\s)/i.test(
                              classes
                            ) || /(?:rewatched|seen this|watched this)\\s*(?:film|movie)?/i.test(
                              label
                            );
                          });
                          const rewatchText = (
                            [
                              rewatchCell?.textContent || '',
                              ...rewatchNodes.map(node => node.textContent || '')
                            ].join(' ')
                          ).replace(/\\s+/g, ' ').trim();
                          const rewatch = rewatchCellIcon || rewatchValues.some(value =>
                            /^(?:1|true|yes)$/i.test(value || '')
                          ) || rewatchActive || !!rewatchMarker ||
                            /^(?:1|true|yes)$/i.test(rewatchText) ||
                            /\\b(?:rewatched|rewatch\\s*[:\\-]?\\s*(?:yes|true)|(?:seen|watched)\\s+(?:this\\s+)?(?:film|movie)\\s+before)\\b/i.test(
                              rewatchText
                            );
                          const href = film?.getAttribute('href') || '';
                          const releaseLink = links.find(a => {
                            const value = a.getAttribute('href') || '';
                            return /\\/(?:films?\\/year|year)\\/\\d{4}\\/?/.test(value);
                          });
                          const releaseText = releaseLink?.textContent || '';
                          const year =
                            (releaseText.match(/\\b(?:18|19|20)\\d{2}\\b/) || [])[0] ||
                            (href.match(/-(\\d{4})\\/?$/) || [])[1] || '';
                          const rating = (
                            ratingIcon?.getAttribute('aria-label') ||
                            ratingNode?.getAttribute('aria-label') ||
                            ratingNode?.getAttribute('title') ||
                            ratingNode?.getAttribute('data-rating') ||
                            ratingNode?.textContent || ''
                          ).replace(/\\s+/g, ' ').trim();
                          return {
                            title: (
                              film?.getAttribute('data-film-name') ||
                              film?.textContent || ''
                            ).trim(),
                            film_url: href,
                            date_href: dateLink?.getAttribute('href') || '',
                            watched_date: time?.getAttribute('datetime') ||
                              (dateCell?.textContent || '').trim(),
                            review_url: review?.getAttribute('href') || '',
                            rewatch: rewatchCell?.classList.contains('icon-status-off') ||
                              rewatchValues.some(value => /^(?:0|false|no)$/i.test(value || ''))
                              ? false : rewatch || (rewatchCell ? false : null),
                            year,
                            rating,
                            poster_url: posterUrl,
                          };
                        }
                        """)
                    if not isinstance(raw, dict):
                        continue
                    data = dict(raw)
                    film_url = str(data.get("film_url") or "")
                    if film_url.startswith("/"):
                        data["film_url"] = urljoin(self.BASE, film_url)
                    review_url = str(data.get("review_url") or "")
                    if review_url.startswith("/"):
                        data["review_url"] = urljoin(self.BASE, review_url)
                    poster_url = str(data.get("poster_url") or "")
                    if poster_url.startswith("//"):
                        data["poster_url"] = f"https:{poster_url}"
                    elif poster_url.startswith("/"):
                        data["poster_url"] = urljoin(self.BASE, poster_url)
                    entry = _films_parse_diary_row(data)
                    if entry.film_url and entry.title:
                        entries.append(entry)
                total = self._diary_total(
                    body_text,
                    page_number,
                    len(entries),
                    max(pagination_pages, default=0),
                )
                if not entries and page_number > 1:
                    # Some responses omit the row classes above or redirect
                    # the paginated route to a challenge page.  Jina exposes a
                    # stable markdown rendering, so use it as the final
                    # page-specific fallback before reporting no entry.
                    reader_result = await self._scrape_diary_reader_routes(
                        ctx.session, username, page_number
                    )
                    if reader_result[1]:
                        return reader_result
                return total, entries
            except commands.BadArgument:
                raise
            except Exception as error:
                self.bot.logger.info(
                    "Letterboxd diary page %s unavailable for %s: %s",
                    page_number,
                    username,
                    error,
                )
                return await self._scrape_diary_reader_routes(
                    ctx.session, username, page_number
                )
            finally:
                if browser is not None:
                    await browser.close()

    @staticmethod
    def _letterboxd_challenge(body: str, title: str) -> bool:
        marker = f"{title}\n{body}".casefold()
        return any(
            text in marker
            for text in (
                "just a moment",
                "cf-chl-",
                "checking your browser",
                "enable javascript and cookies",
            )
        )

    @staticmethod
    def _extract_diary_total(body: str) -> int | None:
        """Extract an explicitly labelled Diary count from profile text."""
        values: list[int] = []
        # The direct profile request is HTML while the Jina fallback is
        # markdown.  Normalize tags as a second pass so ``<a>Diary</a><b>455``
        # is handled the same way as ``Diary\\n455``.
        bodies = (body, html.unescape(re.sub(r"<[^>]+>", "\\n", body)))
        for pattern in (
            r"(?:^|\n)\s*diary\s*\n\s*([\d,]+)\b",
            r"\bdiary\s*[:\-]?\s*([\d,]+)\b",
            r"\b([\d,]+)\s+diary\s+entries?\b",
        ):
            for candidate_body in bodies:
                values.extend(
                    int(value.replace(",", ""))
                    for value in re.findall(pattern, candidate_body, re.IGNORECASE)
                    if value.replace(",", "").isdigit()
                )
        return max(values) if values else None

    @staticmethod
    def _diary_total(
        body: str,
        page_number: int,
        row_count: int,
        page_count: int = 0,
    ) -> int:
        """Extract the diary's total from pagination or its summary text."""
        diary_total = Letterboxd._extract_diary_total(body)
        # ``Showing 1-50 of 123`` is an explicit result count.  Do not use a
        # bare ``of N`` match because ``Page 1 of 12`` describes pages, not
        # diary entries.
        showing_matches = re.findall(
            r"\b(?:showing|displaying)\s+[\d,]+\s*"
            r"(?:[-–—]\s*[\d,]+)?\s+of\s+([\d,]+)\b",
            body,
            re.IGNORECASE,
        )
        explicit_totals = [
            int(value.replace(",", ""))
            for value in showing_matches
            if value.replace(",", "").isdigit()
        ]
        if diary_total is not None:
            total = diary_total
        elif explicit_totals:
            total = max(explicit_totals)
        else:
            total = row_count
            if not page_count:
                page_counts = [
                    int(value)
                    for value in re.findall(
                        r"\bpage\s+\d+\s+of\s+(\d+)\b",
                        body,
                        re.IGNORECASE,
                    )
                    if value.isdigit()
                ]
                page_count = max(page_counts, default=0)
        # A page can expose only a navigation count such as ``Page 1 of 3``.
        # Treat a small ``of`` value as a page count when the DOM also gave us
        # the final page link, while preserving an explicit total such as
        # ``Showing 1-50 of 123 films``.
        if diary_total is None and not explicit_totals and page_count:
            total = page_count * FILMS_PAGE_SIZE
        if page_number > 1:
            total = max(total, (page_number - 1) * FILMS_PAGE_SIZE + row_count)
        return max(total, row_count)

    async def _scrape_diary_reader_routes(
        self, session: aiohttp.ClientSession, username: str, page_number: int
    ) -> tuple[int, list[_DiaryFilm]]:
        """Try both public diary URL layouts through the text mirror."""
        result = await self._scrape_diary_reader(session, username, page_number)
        if result[1] or page_number <= 1:
            return result
        return await self._scrape_diary_reader(
            session,
            username,
            page_number,
            _suffix=f"/films/diary/page/{page_number}/",
        )

    async def _scrape_diary_reader(
        self,
        session: aiohttp.ClientSession,
        username: str,
        page_number: int,
        *,
        _suffix: str | None = None,
    ) -> tuple[int, list[_DiaryFilm]]:
        """Use Jina's read-only rendering when Letterboxd serves a challenge."""
        suffix = (_suffix or _films_diary_suffix(page_number)).lstrip("/")
        reader_url = f"https://r.jina.ai/http://letterboxd.com/{username}/{suffix}"
        try:
            async with session.get(
                reader_url,
                headers={"User-Agent": "Fishie Letterboxd diary lookup"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as response:
                if response.status != 200:
                    return 0, []
                body = await response.text()
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
            return 0, []

        entries: list[_DiaryFilm] = []
        matches = list(
            re.finditer(
                rf"\[([^\]]+)\]\((https?://(?:www\.)?letterboxd\.com/"
                rf"(?:{re.escape(username)}/)?film/[\w-]+(?:/\d+)?/?)\)",
                body,
                re.IGNORECASE,
            )
        )
        for index, match in enumerate(matches):
            title = html.unescape(match.group(1)).strip()
            film_url = match.group(2).strip()
            if not title or title.casefold() in {"review", "reviewed"}:
                continue
            next_start = (
                matches[index + 1].start() if index + 1 < len(matches) else len(body)
            )
            segment = body[match.start() : next_start]
            before = body[max(0, match.start() - 500) : match.start()]
            days = re.findall(r"/diary/for/(\d{4}/\d\d/\d\d)/", before)
            rating_match = re.findall(r"[★☆]{1,5}½?", segment)
            release_match = re.search(r"\b(?:18|19|20)\d{2}\b", segment)
            poster_matches = re.findall(
                r"!\[[^\]]*\]\((https?://[^)]+)\)", before, re.IGNORECASE
            )
            review_match = re.search(
                r"\[[^\]]*(?:review|reviewed)[^\]]*\]\((https?://[^)]+)\)",
                segment,
                re.IGNORECASE,
            )
            entries.append(
                _films_parse_diary_row(
                    {
                        "title": title,
                        "film_url": film_url,
                        "watched_date": days[-1].replace("/", "-") if days else "",
                        "year": release_match.group(0) if release_match else "",
                        "rating": rating_match[-1] if rating_match else "",
                        "poster_url": poster_matches[-1] if poster_matches else "",
                        "review_url": review_match.group(1) if review_match else "",
                        "rewatch": _films_url_is_rewatch(film_url) or bool(
                            re.search(
                                r"\b(?:rewatched|rewatch\s*[:\-]?\s*(?:yes|true)|(?:seen|watched)\s+(?:this\s+)?(?:film|movie)\s+before)\b",
                                segment,
                                re.I,
                            )
                        ),
                    }
                )
            )
            if len(entries) >= FILMS_PAGE_SIZE:
                break
        total = self._diary_total(body, page_number, len(entries))
        return total, entries

    async def _films_fetch_omdb(self, entry: _DiaryFilm) -> dict[str, Any] | None:
        keys = self.bot.config["keys"].get("opendb", [])
        if isinstance(keys, str):
            keys = [keys]
        keys = [str(key).strip() for key in keys if str(key).strip()]
        if not keys:
            return None
        params: dict[str, str] = {
            "apikey": random.choice(keys),
            "plot": "full",
            "r": "json",
            "type": "movie",
            "t": _films_omdb_title(entry.title)[:255],
        }
        if entry.year and entry.year.isdigit():
            params["y"] = entry.year
        try:
            async with self.bot.session.get(
                "https://www.omdbapi.com/",
                params=params,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as response:
                if response.status != 200:
                    return None
                value = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return None
        return (
            value
            if isinstance(value, dict) and value.get("Response") == "True"
            else None
        )

    async def _films_fetch_review(self, review_url: str) -> str | None:
        parsed = urlparse(review_url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname not in {
            "letterboxd.com",
            "www.letterboxd.com",
        }:
            return None
        async with _BROWSERS, async_playwright() as pw:
            browser = None
            try:
                browser = await pw.chromium.launch(
                    headless=True,
                    args=("--disable-blink-features=AutomationControlled",),
                )
                context = await browser.new_context()
                if os.path.isfile(COOKIE_FILE):
                    await self._load_cookies(context, COOKIE_FILE)
                page = await context.new_page()
                await page.goto(
                    review_url, wait_until="domcontentloaded", timeout=20_000
                )
                for selector in (
                    ".js-review-body",
                    ".review .body-text",
                    ".body-text",
                    "[class*='review-body']",
                ):
                    element = await page.query_selector(selector)
                    if element:
                        text = (await element.inner_text()).strip()
                        if text:
                            return _movie_text(text, 2_500)
            except Exception as error:
                self.bot.logger.debug("Letterboxd review fetch failed: %s", error)
            finally:
                if browser is not None:
                    await browser.close()
        return None

    @commands.hybrid_group(name="letterboxd", aliases=("lbxd",), fallback="profile")
    @app_commands.describe(username=_PROFILE_INPUT)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def letterboxd(
        self,
        ctx: Context,
        username: str = commands.param(
            default=commands.Author,
            description=_PROFILE_INPUT,
        ),
    ):
        """View a Letterboxd profile."""
        username = await self._resolve_letterboxd_username(ctx, username)
        url = f"{self.BASE}/{username}/"
        async with ctx.typing():
            snapshot = await self._saved(username, "profile")
            profile = None
            if snapshot and (saved := snapshot.get("profile")):
                profile = (
                    saved["favorites"], saved["recent"], saved["avatar"],
                    saved["stats"], saved["name"], saved["bio"],
                )
            data = await self._scrape_profile(username, url, ctx.session, profile=profile)
            fav_urls, recent_urls, av, stats, dn, bio = data
            view = ToggleView(self, ctx, username, url, dn, av, stats, bio, fav_urls, recent_urls)
            await view.send()

    async def _letterboxd_personal(self, ctx, username, category, sort="watched"):
        if category in {"directors", "actors"} and username in ("rating", "watched"):
            sort, username = username, ctx.author
        async with ctx.typing():
            resolved = await self._resolve_letterboxd_username(ctx, username)
            try:
                async with asyncio.timeout(90):
                    index = self._film_index()
                    result = await index.personal(
                        ctx.session, resolved, category, sort, ctx=ctx
                    )
            except TimeoutError:
                raise commands.BadArgument(
                    "Letterboxd timed out. Try again."
                ) from None
        await result.send(ctx)

    @letterboxd.command(name="update", aliases=("refresh",), with_app_command=False)
    @commands.cooldown(1, 60, commands.BucketType.user)
    async def letterboxd_update(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ) -> None:
        """Refresh your Letterboxd profile once a day."""
        await self.films_update(ctx, username)

    @letterboxd.command(name="import")
    @commands.cooldown(1, 60, commands.BucketType.user)
    @commands.max_concurrency(2, per=commands.BucketType.default)
    @app_commands.describe(archive="Your Letterboxd export ZIP.")
    async def letterboxd_import(
        self, ctx: Context, archive: discord.Attachment | None = None
    ):
        """Import your Letterboxd data privately."""
        if not archive or (ctx.guild and not ctx.interaction):
            return await ctx.send(
                "Attach your [Letterboxd ZIP](https://letterboxd.com/user/exportdata/) "
                "to `/films import` or DM it with `fish letterboxd import`.",
                ephemeral=True,
            )
        if (
            not archive.filename.lower().endswith(".zip")
            or archive.size > exports.MAX_UPLOAD
        ):
            return await ctx.send(
                "Attach the original Letterboxd ZIP (up to 8 MB).", ephemeral=True
            )
        async with ctx.typing(ephemeral=True):
            username = await self._resolve_letterboxd_username(ctx, ctx.author)
            added = await exports.store(
                self.bot.pool, ctx.author.id, username, await archive.read()
            )
        labels = {
            "watched": "film",
            "ratings": "rating",
            "diary": "diary entry",
            "reviews": "review",
            "watchlist": "watchlist item",
        }
        counts = [
            f"{n:,} "
            + (
                label
                if n == 1
                else label[:-1] + "ies"
                if label.endswith("y")
                else label + "s"
            )
            for key, label in labels.items()
            if (n := added.get(key))
        ]
        message = (
            "Added " + ", ".join(counts) + "."
            if counts
            else ("Added missing profile data." if added else "Already up to date.")
        )
        await ctx.send(message, ephemeral=True)

    @letterboxd.command(name="directors")
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.describe(username=_PROFILE_INPUT, sort="Films watched or average rating.")
    async def letterboxd_directors(
        self,
        ctx: Context,
        username: str = commands.param(default=commands.Author),
        sort: Literal["watched", "rating"] = "watched",
    ):
        """See your top directors."""
        await self._letterboxd_personal(ctx, username, "directors", sort)

    @letterboxd.command(name="actors", aliases=("cast",))
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.describe(username=_PROFILE_INPUT, sort="Films watched or average rating.")
    async def letterboxd_actors(
        self,
        ctx: Context,
        username: str = commands.param(default=commands.Author),
        sort: Literal["watched", "rating"] = "watched",
    ):
        """See your top actors."""
        await self._letterboxd_personal(ctx, username, "actors", sort)

    @letterboxd.command(name="collections", aliases=("collection",))
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.describe(username=_PROFILE_INPUT)
    async def letterboxd_collections(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ):
        """Check your film collection progress."""
        await self._letterboxd_personal(ctx, username, "collections")

    @letterboxd.command(name="stats")
    @commands.cooldown(1, 10, commands.BucketType.user)
    @app_commands.describe(username=_PROFILE_INPUT)
    async def letterboxd_stats(
        self, ctx: Context, username: str = commands.param(default=commands.Author)
    ):
        """See your Letterboxd stats."""
        await self._letterboxd_personal(ctx, username, "stats")

    async def _letterboxd_server(self, ctx, category, metric="films"):
        async with ctx.typing():
            try:
                async with asyncio.timeout(90):
                    result = await self._film_index().server(ctx, category, metric)
            except TimeoutError:
                raise commands.BadArgument(
                    "Letterboxd timed out. Try again."
                ) from None
        await result.send(ctx)

    @letterboxd.command(name="leaderboard", aliases=("top",))
    @commands.guild_only()
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    @commands.cooldown(1, 15, commands.BucketType.user)
    @app_commands.describe(
        metric="Total films, watch hours or this year's diary entries."
    )
    async def letterboxd_leaderboard(
        self, ctx: Context, metric: Literal["films", "hours", "diary"] = "films"
    ):
        """Compare film stats in this server."""
        await self._letterboxd_server(ctx, "leaderboard", metric)

    @letterboxd.command(name="popular")
    @commands.guild_only()
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def letterboxd_popular(self, ctx: Context):
        """See this server’s most watched films."""
        await self._letterboxd_server(ctx, "popular")

    @letterboxd.command(name="activity")
    @commands.guild_only()
    @commands.max_concurrency(1, per=commands.BucketType.guild)
    @commands.cooldown(1, 15, commands.BucketType.user)
    async def letterboxd_activity(self, ctx: Context):
        """See recent Letterboxd activity in this server."""
        await self._letterboxd_server(ctx, "activity")

    @commands.hybrid_command(name="movie")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(query="Movie title, year, IMDb ID, or IMDb URL.")
    async def movie(self, ctx: Context, *, query: str):
        """Look up a movie through OMDb."""
        await self._omdb_lookup(ctx, query, "movie")

    @commands.hybrid_command(name="show", aliases=("tv", "series"))
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(query="TV show title, year, IMDb ID, or IMDb URL.")
    async def show(self, ctx: Context, *, query: str):
        """Look up a TV show through OMDb."""
        await self._omdb_lookup(ctx, query, "series")

    async def _omdb_lookup(self, ctx: Context, query: str, media_type: str) -> None:
        query = query.strip()
        if not query:
            label = "TV show" if media_type == "series" else "movie"
            raise commands.BadArgument(f"Provide a {label} title to look up.")

        keys = self.bot.config["keys"].get("opendb", [])
        if isinstance(keys, str):
            keys = [keys]
        keys = [str(key).strip() for key in keys if str(key).strip()]
        if not keys:
            raise commands.CommandError("OMDb is not configured.")

        params = {
            "apikey": random.choice(keys),
            "plot": "full",
            "tomatoes": "true",
            "r": "json",
            "type": media_type,
        }
        imdb_match = re.search(r"imdb\.com/title/(tt\d+)", query, re.IGNORECASE)
        if imdb_match:
            params["i"] = imdb_match.group(1)
        elif re.fullmatch(r"tt\d+", query, re.IGNORECASE):
            params["i"] = query
        else:
            params["t"] = query[:255]

        async with ctx.typing():
            try:
                async with self.bot.session.get(
                    "https://www.omdbapi.com/",
                    params=params,
                    timeout=aiohttp.ClientTimeout(total=10),
                ) as response:
                    if response.status != 200:
                        raise commands.BadArgument(
                            "OMDb could not process that lookup."
                        )
                    movie_data = await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
                raise commands.BadArgument(
                    "OMDb could not process that lookup."
                ) from exc

            if not isinstance(movie_data, dict) or movie_data.get("Response") != "True":
                error = _movie_available(
                    movie_data.get("Error") if isinstance(movie_data, dict) else None
                )
                raise commands.BadArgument(
                    _movie_text(error, 300)
                    if error
                    else "No result was found for that query."
                )
            imdb_id = str(movie_data.get("imdbID", ""))
            pages = await _movie_pages(self.bot.session, imdb_id)
            letterboxd = await _letterboxd_rating(
                self.bot.session, imdb_id, pages.get("Letterboxd")
            )
            if letterboxd:
                page, movie_data["letterboxdRating"] = letterboxd
                pages = {**pages, "Letterboxd": page}

        view = self._movie_view(movie_data, pages)
        await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())

    def _movie_view(
        self, movie_data: dict[str, Any], pages: dict[str, str] | None = None
    ) -> discord.ui.LayoutView:
        title = _movie_text(
            _movie_available(movie_data.get("Title")) or "Unknown movie", 180
        )
        title_display = f"## {title}"

        plot = _movie_text(
            _movie_available(movie_data.get("Plot"))
            or "No plot description available.",
            1_800,
        )
        poster = _movie_safe_url(movie_data.get("Poster"))
        children: list[discord.ui.Item[Any]] = [
            discord.ui.TextDisplay(title_display),
            discord.ui.TextDisplay(plot),
        ]
        if poster:
            children = [
                discord.ui.Section(*children, accessory=discord.ui.Thumbnail(poster))
            ]
        details: list[str] = []
        for label, key in (
            ("Genre", "Genre"),
            ("Director", "Director"),
            ("Writer", "Writer"),
            ("Actors", "Actors"),
            ("Production", "Production"),
            ("Box office", "BoxOffice"),
        ):
            value = _movie_available(movie_data.get(key))
            if value:
                details.append(f"**{label}:** {_movie_text(value, 800)}")
        if str(movie_data.get("Type", "")).casefold() == "series":
            seasons = _movie_available(movie_data.get("totalSeasons"))
            if seasons:
                details.append(f"**Seasons:** {_movie_text(seasons, 80)}")

        if details:
            children.append(discord.ui.Separator())
            children.append(discord.ui.TextDisplay("\n".join(details)[:1_800]))
        ratings = _movie_buttons(movie_data, pages or {})
        if ratings:
            children.append(discord.ui.ActionRow(*ratings))
        if footer := _movie_footer(movie_data):
            children.append(discord.ui.TextDisplay(f"-# {footer}"))

        container = discord.ui.Container(*children, accent_color=self.bot.embedcolor)
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        return view

    async def _scrape_profile(self, username, url, session, *, profile=None):
        key = username.casefold()
        if cached := _PUBLIC_PROFILES.get(key):
            return cached
        task = _PROFILE_TASKS.get(key)
        if task is None:
            if len(_PROFILE_TASKS) >= 12:
                raise commands.BadArgument("Letterboxd is busy. Please try again shortly.")
            task = asyncio.create_task(self._load_profile(username, url, session, profile=profile))
            _PROFILE_TASKS[key] = task
            task.add_done_callback(lambda _: _PROFILE_TASKS.pop(key, None))
        return await asyncio.shield(task)

    async def _load_profile(self, username, url, session, *, profile=None):
        key = username.casefold()
        if profile is None:
            profile = await self._public_profile(session, username)
        if not profile and time.monotonic() >= self._profile_retry_at:
            profile = await self._browser_profile(url, username)

        # RSS can supply artwork and the member's name, but it doesn't list
        # favourites or profile counts. Never treat it as a complete profile.
        feed_name, feed = None, {}
        if not profile or "films" not in profile[3]:
            reader, (feed_name, feed) = await asyncio.gather(
                # The profile home page may be blocked even when child pages load.
                self._public_profile(session, username, reader=True),
                self._scrape_rss_posters(session, username),
            )
            profile = reader or profile
        elif not profile[1] or any(
            src.startswith("/") for src in profile[0] + profile[1]
        ):
            feed_name, feed = await self._scrape_rss_posters(session, username)

        if not hasattr(self, "_last_profiles"):
            self._last_profiles = TTLCache[
                str,
                tuple[
                    list[str], list[str], str | None, dict[str, str], str | None, str
                ],
            ](maxsize=100, ttl=1800)
        if not profile:
            previous = self._last_profiles.get(key)
            if previous and feed_name and previous[4] == feed_name:
                fav, activity, avatar, stats, name, bio = previous
                return (
                    fav,
                    list(feed.values())[:4] or activity,
                    avatar,
                    stats,
                    name,
                    bio,
                )

            films = await self._browser_profile(f"{url}films/", username, films=True)
            if films:
                _, activity, avatar, stats, name, _ = films
                bio = await self._scrape_profile_bio(session, username)
                profile = (
                    [],
                    list(feed.values())[:4] or activity,
                    avatar,
                    stats,
                    name,
                    bio,
                )
            elif feed:
                return [], list(feed.values())[:4], None, {}, feed_name or username, ""
            else:
                raise commands.BadArgument(
                    f"Could not load profile for **{username}**."
                )

        fav, activity, avatar, stats, name, bio = profile
        if "followers" not in stats or "following" not in stats:
            stats.update(await self._scrape_network_stats(session, username))

        activity = activity or list(feed.values())[:4]
        resolved: dict[str, str | None] = {src: feed.get(src, src) for src in fav + activity}
        missing = [src for src, url in resolved.items() if url and url.startswith("/")]
        posters = await asyncio.gather(
            *(self._film_poster(session, src) for src in missing)
        )
        resolved.update(zip(missing, posters))
        favourites = [poster for s in fav if (poster := resolved[s])]
        recent = [poster for s in activity if (poster := resolved[s])]
        result = favourites, recent, avatar, stats, name or feed_name or username, bio
        complete = {"films", "this year", "followers", "following"}.issubset(stats)
        if complete and len(favourites) == len(fav) and len(recent) == len(activity):
            _PUBLIC_PROFILES[key] = result
            self._last_profiles[key] = result
        return result

    async def _film_poster(self, session, path: str) -> str | None:
        """Resolve a lazy poster from its exact film, never from a title search."""
        if not re.fullmatch(r"/film/[\w-]+/", path):
            return None
        if not hasattr(self, "_film_posters"):
            self._film_posters = TTLCache[str, str](maxsize=1024, ttl=3600)
            self._poster_fetches = asyncio.Semaphore(6)
        async with self._poster_fetches:
            if poster := self._film_posters.get(path):
                return poster
            for host in (self.BASE, _PROFILE_EMBED):
                try:
                    async with session.get(
                        host + path,
                        timeout=aiohttp.ClientTimeout(total=3),
                        allow_redirects=False,
                    ) as response:
                        if response.status != 200:
                            continue
                        body = await response.text()
                except (aiohttp.ClientError, TimeoutError, UnicodeError):
                    continue
                for script in re.findall(
                    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
                    body,
                    re.I | re.S,
                ):
                    match = re.search(r'"image"\s*:\s*"([^"]+)"', script)
                    if match and (poster := _poster_url(match[1])):
                        self._film_posters[path] = poster
                        return poster
        return None

    async def _browser_profile(self, url, username, *, films=False):
        try:
            async with _BROWSERS, async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                try:
                    context = await browser.new_context()
                    if os.path.isfile(COOKIE_FILE):
                        await self._load_cookies(context, COOKIE_FILE)
                    page = await context.new_page()
                    response = await page.goto(
                        url, wait_until="domcontentloaded", timeout=10000
                    )
                    if response and response.status == 404:
                        raise commands.BadArgument(f"No Letterboxd user found for **{username}**.")
                    if (response and response.status >= 400) or self._letterboxd_challenge(
                        "", await page.title()
                    ):
                        if not films:
                            self._profile_retry_at = time.monotonic() + 300
                        return None
                    if await page.query_selector(".error-message"):
                        raise commands.BadArgument(f"No Letterboxd user found for **{username}**.")
                    selector = "div.poster-grid" if films else "#favourites, #recent-activity"
                    if not await page.query_selector(selector):
                        return None
                    try:
                        await page.wait_for_function(
                            """selector => {
                                const items = Array.from(document.querySelectorAll(selector))
                                    .flatMap(el => Array.from(el.querySelectorAll('li.griditem')).slice(0, 4));
                                return items.length > 0 && items.every(el => {
                                    const img = el.querySelector('img');
                                    const url = img?.currentSrc || img?.src || '';
                                    return url && !url.includes('empty-poster');
                                });
                            }""",
                            arg=selector,
                            timeout=2500,
                        )
                    except PlaywrightTimeout:
                        pass
                    fav = [] if films else await self._scrape_posters(page, "#favourites")
                    recent = await self._scrape_posters(
                        page, "div.poster-grid" if films else "#recent-activity"
                    )
                    if not fav and not recent:
                        return None
                    return (
                        fav, recent, await self._scrape_avatar(page),
                        await self._scrape_stats(page), await self._scrape_display_name(page),
                        await self._scrape_bio(page),
                    )
                finally:
                    await browser.close()
        except (PlaywrightError, OSError) as exc:
            self.bot.logger.debug("Letterboxd navigation unavailable: %s", type(exc).__name__)
            return None

    async def _public_profile(self, session, username, *, reader=False):
        """Parse Letterboxd's public embed page or the reader's HTML fallback."""
        headers = {"User-Agent": "Fishie Letterboxd lookup"}
        sources = (f"{_PROFILE_EMBED}/",)
        if reader:
            headers["X-Return-Format"] = "html"
            sources = (_PROFILE_READER, _PROFILE_READER.replace("/https:", "/http:"))
        for source in sources:
            try:
                async with session.get(
                    f"{source}{username}/",
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=10 if reader else 4),
                ) as response:
                    if response.status == 429:
                        return None
                    if response.status != 200:
                        continue
                    body = await response.text()
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
                continue

            if self._letterboxd_challenge(body[:300], ""):
                continue
            dom = await asyncio.to_thread(BeautifulSoup, body, "html.parser")
            owner = dom.select_one("body[data-owner]")
            if (
                not owner
                or str(owner.get("data-owner")).casefold() != username.casefold()
            ):
                continue
            stats = {}
            for stat in dom.select(".profile-stats .statistic"):
                label = stat.select_one(".definition")
                value = stat.select_one(".value")
                if label and value:
                    stats[label.get_text(strip=True).casefold()] = value.get_text(
                        strip=True
                    )
            if "films" not in stats:
                continue
            avatar = dom.select_one(".profile-avatar img[src]")
            avatar_url = str(avatar["src"]) if avatar else ""
            if not avatar_url.startswith("https://secure.gravatar.com/avatar/"):
                avatar_url = _poster_url(avatar_url)
            name = dom.select_one(".person-display-name .label")
            bio = dom.select_one(".js-bio-content, .profile-bio")
            fav = await self._scrape_posters(dom, "#favourites")
            recent = await self._scrape_posters(dom, "#recent-activity")
            if not hasattr(self, "_profile_reviews"):
                self._profile_reviews = TTLCache(maxsize=100, ttl=600)
            self._profile_reviews[username.casefold()] = await self._scrape_reviews(dom)
            return (
                fav,
                recent,
                avatar_url,
                stats,
                name.get_text(strip=True) if name else None,
                bio.get_text(" ", strip=True) if bio else "",
            )
        return None

    async def _scrape_rss_posters(self, session, username):
        """Read recent poster URLs from Letterboxd's public RSS feed."""
        try:
            async with session.get(
                f"{self.BASE}/{username}/rss/",
                headers={"User-Agent": "Fishie Letterboxd lookup"},
                timeout=aiohttp.ClientTimeout(total=5),
            ) as response:
                if response.status != 200:
                    return None, {}
                body = await response.text()
            root = ET.fromstring(body)
        except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError, ET.ParseError):
            return None, {}

        name = (
            (root.findtext("channel/title") or "").removeprefix("Letterboxd - ").strip()
        )
        posters: dict[str, str] = {}
        for item in root.findall("channel/item"):
            path = urlparse(item.findtext("link") or "").path
            film = re.fullmatch(r"/[^/]+(/film/[\w-]+/)(?:\d+/)?", path)
            if not film:
                continue
            match = re.search(
                r"<img[^>]+src=[\"']([^\"']+)",
                html.unescape(item.findtext("description") or ""),
                re.IGNORECASE,
            )
            if match and (poster := _poster_url(match[1])):
                posters.setdefault(film[1], poster)
        return name or None, posters

    async def _scrape_reviews_profile(self, username):
        cached = getattr(self, "_profile_reviews", {}).get(username.casefold())
        if cached is not None:
            return cached
        snapshot = await self._saved(username, "reviews")
        if snapshot and "reviews" in snapshot:
            recent = [
                _ReviewPreview(r["title"], r["url"], r.get("rating"), r.get("review", ""))
                for _, r in letterboxd_sync.by_watch_date(snapshot["reviews"])[:2]
            ]
            return recent, []
        async with _BROWSERS, async_playwright() as pw:
            browser = None
            try:
                browser = await pw.chromium.launch(headless=True)
                context = await browser.new_context()
                if os.path.isfile(COOKIE_FILE):
                    await self._load_cookies(context, COOKIE_FILE)
                page = await context.new_page()
                # The profile home route is currently challenged by
                # Letterboxd's edge protection. The reviews child page is
                # public and contains the same review sections.
                response = await page.goto(
                    f"{self.BASE}/{username}/reviews/",
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                if (response and response.status >= 400) or self._letterboxd_challenge(
                    "", await page.title()
                ):
                    raise commands.BadArgument(
                        "Letterboxd reviews are temporarily unavailable. Try again shortly."
                    )
                await page.wait_for_selector("body", timeout=15000)
                if await page.query_selector(".error-message"):
                    raise commands.BadArgument(
                        f"No Letterboxd user found for **{username}**."
                    )
                return await self._scrape_reviews(page)
            except commands.BadArgument:
                raise
            except Exception as error:
                self.bot.logger.exception(
                    "Letterboxd review scrape failed for %s", username
                )
                raise commands.BadArgument(
                    f"Could not load reviews for **{username}**."
                ) from error
            finally:
                if browser is not None:
                    await browser.close()

    @staticmethod
    async def _scrape_posters(page, selector) -> list[str]:
        if not isinstance(page, BeautifulSoup):
            markup = await page.eval_on_selector_all(
                selector, "els => els.map(el => el.outerHTML).join('')"
            )
            page = await asyncio.to_thread(BeautifulSoup, markup, "html.parser")
        sources = []
        for item in page.select(f"{selector} li.griditem")[:4]:
            image = item.select_one("img")
            if image:
                candidates = [
                    src.strip().split(" ")[0]
                    for src in reversed(str(image.get("srcset", "")).split(","))
                ]
                candidates.extend(
                    [str(image.get("src", "")), str(image.get("data-src", ""))]
                )
                poster = next(
                    (url for src in candidates if (url := _poster_url(src))), None
                )
                if poster:
                    sources.append(poster)
                    continue
            # Keep the slot in order even when the image hasn't lazy-loaded.
            film = item.select_one("[data-item-link]")
            if film and re.fullmatch(r"/film/[\w-]+/", str(film["data-item-link"])):
                sources.append(str(film["data-item-link"]))
        return sources

    async def _scrape_network_stats(self, session, username):
        """Read public follower/following counts from Letterboxd network pages."""

        async def _fetch(kind):
            for host in (_PROFILE_EMBED, self.BASE):
                try:
                    async with session.get(
                        f"{host}/{username}/{kind}/",
                        headers={"User-Agent": "Fishie Letterboxd lookup"},
                        timeout=aiohttp.ClientTimeout(total=3),
                    ) as response:
                        if response.status != 200:
                            continue
                        body = await response.text()
                except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
                    continue

                for anchor in re.findall(r"<a\b[^>]*>", body, re.IGNORECASE):
                    href_match = re.search(
                        r"\bhref=[\"']([^\"']+)[\"']", anchor, re.IGNORECASE
                    )
                    title_match = re.search(
                        r"\btitle=[\"']([^\"']+)[\"']", anchor, re.IGNORECASE
                    )
                    if not href_match or not title_match:
                        continue
                    path = href_match.group(1).split("?", 1)[0].strip("/").split("/")
                    if len(path) != 2 or path[0].casefold() != username.casefold():
                        continue
                    if path[1].casefold() != kind:
                        continue
                    count = re.search(
                        r"(\d[\d,]*)\s*(?:people|followers|following)?",
                        html.unescape(title_match.group(1)),
                        re.IGNORECASE,
                    )
                    if count:
                        return count.group(1)
                break
            return None

        following, followers = await asyncio.gather(
            _fetch("following"), _fetch("followers")
        )
        result = {}
        if followers is not None:
            result["followers"] = followers
        if following is not None:
            result["following"] = following
        return result

    async def _scrape_profile_bio(self, session, username):
        """Attempt to read the profile bio from public profile markup."""
        for host in (_PROFILE_EMBED, self.BASE):
            try:
                async with session.get(
                    f"{host}/{username}/",
                    headers={"User-Agent": "Fishie Letterboxd lookup"},
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as response:
                    if response.status != 200:
                        continue
                    body = await response.text()
            except (aiohttp.ClientError, asyncio.TimeoutError, UnicodeError):
                continue

            for match in re.finditer(
                r"<(?:div|p)\b[^>]*class=[\"'][^\"']*"
                r"(?:js-bio-content|profile-bio|bio)[^\"']*[\"'][^>]*>"
                r"(.*?)</(?:div|p)>",
                body,
                re.IGNORECASE | re.DOTALL,
            ):
                value = re.sub(r"<br\s*/?>", "\n", match.group(1), flags=re.I)
                value = re.sub(r"<[^>]+>", "", value)
                value = html.unescape(value).strip()
                if value:
                    return value
        return ""

    async def _scrape_avatar(self, page):
        img = await page.query_selector(".profile-avatar img, .profile-mini-person img")
        return await img.get_attribute("src") if img else None

    async def _scrape_display_name(self, page):
        for selector in (
            ".person-display-name .label",
            ".profile-mini-person .title-3 a",
        ):
            el = await page.query_selector(selector)
            if el:
                try:
                    return (await el.inner_text()).strip()
                except Exception:
                    pass
        return None

    async def _scrape_bio(self, page):
        for selector in (
            ".bio .js-bio-content",
            ".js-bio-content",
            ".profile-bio",
            "[data-bio]",
        ):
            el = await page.query_selector(selector)
            if not el:
                continue
            try:
                value = (await el.inner_text()).strip()
            except Exception:
                value = ""
            if not value:
                value = (await el.get_attribute("data-bio") or "").strip()
            if value:
                return value
        return ""

    async def _scrape_stats(self, page):
        r = {}
        for el in await page.query_selector_all(".profile-stats .statistic a"):
            ve = await el.query_selector(".value")
            de = await el.query_selector(".definition")
            if ve and de:
                try:
                    r[(await de.inner_text()).strip().lower()] = (
                        await ve.inner_text()
                    ).strip()
                except Exception:
                    pass
        if not r:
            heading = await page.query_selector("h1.section-heading .tooltip")
            if heading:
                title = (
                    await heading.get_attribute("title")
                    or await heading.get_attribute("data-original-title")
                    or ""
                )
                match = re.search(r"([\d,]+)\s+films?", title, re.IGNORECASE)
                if match:
                    r["films"] = match.group(1)
        for section in await page.query_selector_all("aside .section"):
            heading = await section.query_selector("h3.section-heading")
            if not heading:
                continue
            label = (await heading.inner_text()).strip().casefold()
            if label not in {"following", "followers"}:
                continue
            count = await section.query_selector("a.all-link")
            if count:
                value = (await count.inner_text()).strip()
                if value:
                    r[label] = value
        for link in await page.query_selector_all(
            'a[href$="/following/"][title], a[href$="/followers/"][title]'
        ):
            href = await link.get_attribute("href") or ""
            label = href.rstrip("/").rsplit("/", 1)[-1].casefold()
            if label not in {"following", "followers"}:
                continue
            title = html.unescape(await link.get_attribute("title") or "")
            match = re.search(r"(\d[\d,]*)", title)
            if match:
                r[label] = match.group(1)
        return r

    async def _scrape_reviews(self, page):
        if not isinstance(page, BeautifulSoup):
            page = await asyncio.to_thread(
                BeautifulSoup, await page.content(), "html.parser"
            )
        recent, popular = [], []
        for section in page.select("section.section"):
            heading = section.select_one("h2")
            if not heading:
                continue
            label = heading.get_text(strip=True).casefold()
            if "recent review" in label:
                target = recent
            elif "popular review" in label:
                target = popular
            else:
                continue
            for article in section.select("article")[:2]:
                link = article.select_one(".primaryname a[href], h2 a[href]")
                if not link:
                    continue
                path = str(link["href"])
                if not re.fullmatch(r"/(?:[\w-]+/)?film/[\w-]+/(?:\d+/)?", path):
                    continue
                rating = article.select_one(".inline-rating svg[aria-label]")
                text = article.select_one(".js-review-body p, .body-text p")
                if article.select_one(".js-spoiler-container, .js-review-body[hidden]"):
                    text = None
                target.append(
                    _ReviewPreview(
                        link.get_text(strip=True),
                        self.BASE + path,
                        str(rating["aria-label"]) if rating else "",
                        text.get_text(" ", strip=True) if text else "",
                    )
                )
        return recent, popular

    @staticmethod
    async def _load_cookies(context, path):
        cookies = []
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                p = line.split("\t")
                if len(p) >= 7:
                    cookies.append(
                        dict(
                            name=p[5],
                            value=p[6],
                            domain=p[0],
                            path=p[2],
                            secure=p[3] == "TRUE",
                            httpOnly=False,
                        )
                    )
        if cookies:
            await context.add_cookies(cookies)


    @staticmethod
    def _decode_poster(data):
        with Image.open(BytesIO(data)) as source:
            if (
                source.width > MAX_IMAGE_DIMENSION
                or source.height > MAX_IMAGE_DIMENSION
                or source.width * source.height > MAX_IMAGE_PIXELS
            ):
                raise ValueError("poster dimensions exceed the safe limit")
            image = source.convert("RGB")
            image.load()
            return image

    async def _poster_row(self, session, urls: list[str]) -> bytes | None:
        key = tuple(urls[:4])
        if not key:
            return None
        async with _POSTER_LOCKS[hash(key) % len(_POSTER_LOCKS)]:
            if row := _POSTER_ROWS.get(key):
                return row
            images = await self._download_posters(session, key)
            if len(images) != len(key):
                self.bot.logger.debug("Loaded %d of %d Letterboxd posters", len(images), len(key))
            if not images:
                return None
            row = (await self._stitch_row(images)).getvalue()
            if len(images) == len(key):
                _POSTER_ROWS[key] = row
            return row

    @staticmethod
    async def _download_posters(session, urls):
        async def _download(url):
            if not (url := _poster_url(url)):
                return None
            try:
                async with session.get(
                    url,
                    headers={"Referer": "https://letterboxd.com/"},
                    timeout=aiohttp.ClientTimeout(total=5),
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 200:
                        d = await _read_remote_image(resp)
                        if d is None:
                            return None
                        return await asyncio.to_thread(Letterboxd._decode_poster, d)
            except (
                aiohttp.ClientError,
                asyncio.TimeoutError,
                OSError,
                ValueError,
                Image.DecompressionBombError,
            ):
                return None
            return None

        results = await asyncio.gather(*(_download(url) for url in urls))
        return [image for image in results if isinstance(image, Image.Image)]

    @staticmethod
    @to_thread
    def _stitch_row(images):
        h = POSTER_HEIGHT
        resized = []
        tw = 0
        for img in images:
            r = h / img.height
            w = max(1, min(h * 2, int(img.width * r)))
            resized.append(img.resize((w, h), Image.Resampling.LANCZOS))
            tw += w
        c = Image.new("RGB", (tw, h), (255, 255, 255))
        x = 0
        for img in resized:
            c.paste(img, (x, 0))
            x += img.width
        b = BytesIO()
        c.save(b, format="PNG", compress_level=2)
        return b


class FilmsPageSource:
    """Lazy Components V2 source for one Letterboxd diary film per page."""

    def __init__(self, cog: Letterboxd, ctx: Context, cache: _FilmsCache) -> None:
        self.cog = cog
        self.ctx = ctx
        self.cache = cache

    def get_max_pages(self) -> int:
        return self.cache.page_count

    async def prepare_page(self, page_number: int) -> bool:
        return await self.cog._films_prepare_page(
            self.ctx, self.cache, max(0, page_number)
        )

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        diary_page = _films_page_for_index(page_number, self.cache.page_size)
        entries = self.cache.pages.get(diary_page, [])
        offset = page_number % self.cache.page_size
        if offset >= len(entries):
            return [discord.ui.TextDisplay("That diary entry is not available.")]

        entry = entries[offset]
        return _viewing_card(
            entry,
            self.cache.username,
            "diary",
            page_number,
            self.get_max_pages(),
            _review_excerpt(entry.review_text, 200),
        )


@dataclass(slots=True)
class _ReviewPreview:
    title: str
    film_url: str
    rating: str | None
    text: str

    def summary(self) -> str:
        title = result_label(self.title, 90)
        if url := _movie_safe_url(self.film_url):
            title = f"[{title}]({url})"
        if self.rating:
            title += f"  {_movie_text(self.rating, 25)}"
        if excerpt := _review_excerpt(self.text):
            title += f"\n> {excerpt}"
        return title


def _profile_summary(stats: dict[str, str], bio: str) -> str:
    lines = []
    if bio:
        lines.append(_movie_text(" ".join(bio.split()), 180))
    for group in (("films", "this year"), ("followers", "following")):
        values = []
        for key in group:
            if key not in stats:
                continue
            value = _movie_text(stats[key], 20)
            label = key.removesuffix("s") if value == "1" else key
            values.append(f"**{value}** {label}")
        if values:
            lines.append(" · ".join(values))
    return "\n".join(lines)


class ToggleView(discord.ui.View):
    message: discord.Message

    def __init__(
        self, cog, ctx, username, url, dn, av, stats, bio, fav_urls, recent_urls
    ):
        super().__init__(timeout=600)
        self.cog = cog
        self.ctx = ctx
        self.username = username
        self.url = url
        self.dn = dn or username
        self.av = av
        self.stats = stats
        self.bio = bio
        self._urls = {"favs": fav_urls, "recent": recent_urls}
        self._rows: dict[str, bytes] = {}
        self._reviews_embed = None
        self._review_lock = asyncio.Lock()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message("Use `/films profile` to open your own.", ephemeral=True)
        return False

    def _update_buttons(self, active: str | None) -> None:
        for key, button in (
            ("favs", self.favs_btn),
            ("recent", self.recent_btn),
            ("reviews", self.reviews_btn),
        ):
            button.disabled = active == key or (key in self._urls and not self._urls[key])
            button.style = (
                discord.ButtonStyle.primary if active == key else discord.ButtonStyle.secondary
            )

    def _embed(self, *, reviews: bool = False) -> discord.Embed:
        name = " ".join(self.dn.split())[:100] or self.username
        if name.casefold() != self.username.casefold():
            name += f" (@{self.username})"
        url = self.url + "reviews/" if reviews else self.url
        embed = discord.Embed(color=self.ctx.bot.embedcolor, url=url)
        embed.set_author(name=name, url=url, icon_url=self.av or LBD_LOGO)
        if not reviews:
            embed.description = _profile_summary(self.stats, self.bio) or None
        return embed

    async def _grid(self, tab: str):
        row = self._rows.get(tab)
        if not row:
            row = await self.cog._poster_row(self.ctx.session, self._urls[tab])
            if not row:
                return None
            self._rows[tab] = row
        embed = self._embed()
        embed.set_image(url=f"attachment://{tab}.png")
        self._update_buttons(tab)
        # discord.File is single-use, even when revisiting an already rendered row.
        return embed, discord.File(BytesIO(row), filename=f"{tab}.png")

    async def send(self):
        for tab in ("favs", "recent"):
            if grid := await self._grid(tab):
                embed, file = grid
                self.message = await self.ctx.send(embed=embed, file=file, view=self)
                return
        self._update_buttons(None)
        self.message = await self.ctx.send(embed=self._embed(), view=self)

    async def _show_grid(self, interaction, tab):
        await interaction.response.defer()
        grid = await self._grid(tab)
        if not grid:
            await interaction.followup.send("Could not load those posters.", ephemeral=True)
            return
        embed, file = grid
        await interaction.edit_original_response(embed=embed, view=self, attachments=[file])

    async def _load_reviews(self, interaction):
        if self._reviews_embed:
            return True
        try:
            recent, popular = await self.cog._scrape_reviews_profile(self.username)
        except commands.BadArgument as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return False
        if not recent and not popular:
            await interaction.followup.send("No reviews found.", ephemeral=True)
            return False
        embed = self._embed(reviews=True)
        seen = set()
        sections = []
        for heading, items in (("Recent", recent), ("Popular", popular)):
            summaries = []
            for review in items:
                if review.film_url and review.film_url in seen:
                    continue
                summaries.append(review.summary())
                seen.add(review.film_url)
            if summaries:
                sections.append(f"**{heading}**\n" + "\n".join(summaries))
        embed.description = "\n\n".join(sections)
        self._reviews_embed = embed
        return True

    @discord.ui.button(label="Favorites", style=discord.ButtonStyle.blurple, row=0)
    async def favs_btn(self, interaction, button):
        await self._show_grid(interaction, "favs")

    @discord.ui.button(label="Recent", style=discord.ButtonStyle.blurple, row=0)
    async def recent_btn(self, interaction, button):
        await self._show_grid(interaction, "recent")

    @discord.ui.button(label="Reviews", style=discord.ButtonStyle.green, row=0)
    async def reviews_btn(self, interaction, button):
        await interaction.response.defer()
        async with self._review_lock:
            if not await self._load_reviews(interaction):
                return
        self._update_buttons("reviews")
        await interaction.edit_original_response(
            embed=self._reviews_embed, view=self, attachments=[]
        )

    async def on_timeout(self):
        for c in self.children:
            if isinstance(c, discord.ui.Button):
                c.disabled = True
        message = getattr(self, "message", None)
        if message is not None:
            try:
                await message.edit(view=self)
            except discord.HTTPException:
                pass
