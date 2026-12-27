"""Public Letterboxd watched lists, shared film metadata and server summaries."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
import sqlite3
import time
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass, field
from email.utils import parsedate_to_datetime
from typing import Any, Literal, Mapping, overload
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from cachetools import TTLCache
from discord.ext import commands

from utils.discovery import LookupUnavailable, Results, label, lookup
from utils.vars import USER_BADGES_PATH

from . import letterboxd_import as exports
from .letterboxd_card import StatsCard

_SITE = "https://letterboxd.com"
_EMBED = "https://embed.letterboxd.com"
_USERNAME = re.compile(r"[a-zA-Z0-9_-]{2,30}")
_SLUG = re.compile(r"[a-zA-Z0-9_-]{1,160}")
_MAX_PAGES = 100
_BATCH_SIZE = 80
_CREDITS_PATH = USER_BADGES_PATH.parent / ".letterboxd-credits.sqlite3"
_CREDIT_LIMIT = 12_000
_CREDITS = """SELECT ?slug ?role ?id ?name WHERE {
  VALUES ?slug { FILMS }
  ?film wdt:P6127 ?slug .
  VALUES (?p ?role) { (wdt:P161 "actors") (wdt:P57 "directors") (wdt:P136 "genres") (wdt:P179 "series") (wdt:P2047 "runtime") }
  ?film ?p ?item .
  BIND(STRAFTER(STR(?item), "/entity/") AS ?id)
  OPTIONAL { ?item rdfs:label ?en FILTER(LANG(?en)="en") }
  OPTIONAL { ?item rdfs:label ?mul FILTER(LANG(?mul)="mul") }
  BIND(COALESCE(STR(?en),STR(?mul),STR(?item)) AS ?name)
}"""
_COLLECTIONS = """SELECT DISTINCT ?id ?slug WHERE {
  VALUES ?series { SERIES }
  VALUES ?kind { wd:Q24856 wd:Q13593818 wd:Q67655225 wd:Q112110670 wd:Q127402430 }
  ?series wdt:P31 ?kind .
  ?movie wdt:P179 ?series ; wdt:P6127 ?slug ; wdt:P577 ?date .
  FILTER(?date <= NOW())
  BIND(STRAFTER(STR(?series), "/entity/") AS ?id)
}"""


@dataclass(frozen=True, slots=True)
class Film:
    title: str
    rating: int  # half-stars, zero for unrated


@dataclass(slots=True)
class Library:
    films: dict[str, Film]
    total: int

    @classmethod
    def from_snapshot(cls, snapshot):
        films = {
            slug: Film(title, rating) for slug, (title, rating) in snapshot["films"]
        }
        return cls(films, len(films))


@dataclass(slots=True)
class Credits:
    actors: dict[str, str] = field(default_factory=dict)
    directors: dict[str, str] = field(default_factory=dict)
    genres: dict[str, str] = field(default_factory=dict)
    series: dict[str, str] = field(default_factory=dict)
    runtime: int = 0


def _disk_credits(path, keys=(), *, save=None):
    """Only public film metadata survives restarts; no viewers or ratings."""
    now = int(time.time())
    try:
        with closing(sqlite3.connect(path, timeout=1)) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS credits (slug TEXT PRIMARY KEY, expires INTEGER, data TEXT)"
            )
            if save is not None:
                db.executemany(
                    "INSERT OR REPLACE INTO credits VALUES (?, ?, ?)",
                    (
                        (slug, now + 7 * 86400, json.dumps(asdict(item)))
                        for slug, item in save.items()
                        if item.directors or item.actors
                    ),
                )
                db.execute("DELETE FROM credits WHERE expires <= ?", (now,))
                db.execute(
                    "DELETE FROM credits WHERE rowid IN (SELECT rowid FROM credits ORDER BY rowid DESC LIMIT -1 OFFSET ?)",
                    (_CREDIT_LIMIT,),
                )
                return {}
            found = {}
            for start in range(0, len(keys), 500):
                group = keys[start : start + 500]
                params = ",".join("?" for _ in group)
                for slug, data in db.execute(
                    f"SELECT slug, data FROM credits WHERE expires > ? AND slug IN ({params})",
                    (now, *group),
                ):
                    found[slug] = Credits(**json.loads(data))
            return found
    except (sqlite3.Error, TypeError, ValueError):
        # A read-only filesystem or a corrupt cache must not break lookups.
        return {}


@dataclass(frozen=True, slots=True)
class Entry:
    timestamp: int
    title: str
    path: str
    action: str
    rating: str


def _grid(body: str, user: str) -> tuple[dict[str, Film], int, int]:
    dom = BeautifulSoup(body, "lxml")
    owner = dom.select_one("body[data-owner]")
    if not owner or str(owner["data-owner"]).casefold() != user.casefold():
        raise commands.BadArgument("Couldn't read that public Letterboxd film list.")
    films = {}
    for item in dom.select(".poster-grid li.griditem"):
        poster = item.select_one("[data-item-slug]")
        if not poster or not _SLUG.fullmatch(str(poster["data-item-slug"])):
            continue
        slug = str(poster["data-item-slug"])
        title = poster.get("data-item-full-display-name") or poster.get(
            "data-item-name"
        )
        star = item.select_one(".rating")
        rating = (
            re.search(r"\brated-(10|[1-9])\b", " ".join(star["class"]))
            if star
            else None
        )
        films[slug] = Film(str(title or slug), int(rating[1]) if rating else 0)
    pages = max(
        (int(a.text) for a in dom.select(".paginate-page a") if a.text.isdigit()),
        default=1,
    )
    count = dom.select_one("h1.section-heading [title]")
    match = re.search(r"[\d,]+", str(count["title"])) if count else None
    if (
        not films
        and not (match and match[0] == "0")
        and not dom.select_one(".empty-message, .empty-state, .no-results")
    ):
        raise commands.BadArgument("Couldn't verify that Letterboxd film list.")
    return films, int(match[0].replace(",", "")) if match else len(films), pages


def _activity(body: str, user: str) -> list[Entry]:
    try:
        feed = ET.fromstring(body)
    except ET.ParseError:
        raise commands.BadArgument("Couldn't read the Letterboxd feed.") from None
    entries = []
    for item in feed.findall("channel/item"):
        title = item.findtext("{*}filmTitle")
        path = urlparse(item.findtext("link") or "").path
        if not title or not re.fullmatch(
            rf"/{re.escape(user)}/film/[\w-]+/(?:\d+/)?", path, re.I
        ):
            continue
        try:
            timestamp = int(
                parsedate_to_datetime(item.findtext("pubDate") or "").timestamp()
            )
        except (ValueError, TypeError, OverflowError):
            continue
        rating = item.findtext("{*}memberRating") or ""
        if not re.fullmatch(r"[0-5](?:\.[05])?", rating):
            rating = ""
        action = "rewatched" if item.findtext("{*}rewatch") == "Yes" else "watched"
        if (item.findtext("guid") or "").startswith("letterboxd-review-"):
            action = "reviewed"
        entries.append(Entry(timestamp, title, path, action, rating))
    return entries


def _diary_page(body: str, user: str) -> tuple[int, int]:
    dom = BeautifulSoup(body, "lxml")
    if not dom.body or str(dom.body.get("data-owner")).casefold() != user.casefold():
        raise commands.BadArgument("Couldn't read that Letterboxd diary.")
    count = len(dom.select("tr.diary-entry-row"))
    pages = max(
        (int(a.text) for a in dom.select(".paginate-page") if a.text.isdigit()),
        default=1,
    )
    return count, pages


def _published(body, user):
    dom = BeautifulSoup(body, "lxml")
    if not dom.body or str(dom.body.get("data-owner")).casefold() != user.casefold():
        return {}
    summary = {}
    for stat in dom.select(".yir-member-stats .statistic"):
        key, value = stat.select_one(".definition"), stat.select_one(".value")
        if (
            key
            and value
            and (n := value.get_text(strip=True).replace(",", "")).isdigit()
        ):
            summary[key.get_text(strip=True).lower()] = int(n)
    return summary


def _ratings(body, user):
    dom = BeautifulSoup(body, "lxml")
    if not dom.body or str(dom.body.get("data-owner")).casefold() != user.casefold():
        return {}
    bars = dom.select(".rating-histogram .plot .column")
    counts = {}
    if len(bars) == 10:
        for n, bar in enumerate(bars, 1):
            anchor = bar.select_one("a[title]")
            if anchor and (value := re.match(r"[\d,]+", str(anchor["title"]))):
                counts[n] = int(value[0].replace(",", ""))
    return counts


def _published_people(body, user):
    dom = BeautifulSoup(body, "lxml")
    people = []
    for item in dom.select(".yir-person-list-data"):
        a = item.select_one(".yir-secondary-heading a[href]")
        score = item.select_one(".yir-label")
        if (
            a
            and score
            and re.fullmatch(rf"/{user}/films/with/[\w./-]+/", str(a["href"]), re.I)
        ):
            people.append(
                (a.get_text(strip=True), score.get_text(strip=True), str(a["href"]))
            )
    return people


def _published_collections(body, user):
    dom = BeautifulSoup(body, "lxml")
    groups = {}
    for anchor in dom.select(".yir-collections h3 a[href]"):
        link = str(anchor["href"])
        count = anchor.parent.select_one(".value") if anchor.parent else None
        if count and re.fullmatch(r"/films/in/[\w-]+/[\w/-]*", link):
            values = re.findall(r"\d+", count.get_text())
            if values and int(values[-1]) > 0:
                groups[link] = (
                    anchor.get_text(strip=True),
                    int(values[0]),
                    int(values[-1]),
                )
    return groups


def _genres(body, user):
    dom = BeautifulSoup(body, "lxml")
    return [
        a.get_text(strip=True)
        for a in dom.select(
            "#genres-most-watched .yir-genres a.film-breakdown-graph-bar-label"
        )[:3]
    ]


class FilmIndex:
    """Cache only public per-account data and shared film details, never guild membership."""

    def __init__(self, *, cache_path=_CREDITS_PATH, snapshot=None):
        self.snapshot = snapshot
        self.cache_path = cache_path
        self.pages = TTLCache[tuple[str, str], Any](maxsize=600, ttl=900)
        self.libraries = TTLCache[str, Library](maxsize=96, ttl=900)
        self._library_locks = [asyncio.Lock() for _ in range(64)]
        self.feeds = TTLCache[str, list[Entry]](maxsize=250, ttl=180)
        self.credits = TTLCache[str, Credits](maxsize=_CREDIT_LIMIT, ttl=86400)
        self.collections = TTLCache[str, set[str]](maxsize=4000, ttl=86400)
        self._http = asyncio.Semaphore(5)
        self._batch = asyncio.Semaphore(2)
        self._locks = [asyncio.Lock() for _ in range(64)]

    def _invalidate(self, user):
        for key in list(self.pages):
            if key[0] == user:
                self.pages.pop(key, None)
        self.feeds.pop(user, None)

    async def _fetch(self, session, user, path, parser):
        if not _USERNAME.fullmatch(user):
            raise commands.BadArgument("Provide a Letterboxd username or profile link.")
        async with self._http:
            url = (
                f"{_EMBED}{path}"
                if path.startswith("/csi/")
                else f"{_EMBED}/{user}/{path}"
            )
            body = await lookup(session, "Letterboxd", url, html=True)
            return await asyncio.to_thread(parser, body, user)

    async def _read(self, session, user, path, parser) -> Any:
        if not _USERNAME.fullmatch(user):
            raise commands.BadArgument("Provide a Letterboxd username or profile link.")
        key = (user, path)
        cache: TTLCache[Any, Any] = self.pages
        if path == "rss/":
            key, cache = user, self.feeds
        async with self._locks[hash(key) % len(self._locks)]:
            if key not in cache:
                cache[key] = await self._fetch(session, user, path, parser)
            return cache[key]

    async def _saved_library(self, user):
        if cached := self.libraries.get(user):
            return cached
        if self.snapshot:
            saved = await self.snapshot(user, "films")
            if saved and "films" in saved:
                cached = Library.from_snapshot(saved)
                self.libraries[user] = cached
                return cached
        return None

    async def library(self, session, user, *, update=False) -> Library:
        user = user.casefold()
        async with self._library_locks[hash(user) % len(self._library_locks)]:
            if not update and (library := await self._saved_library(user)):
                return library
            library = await self._load_library(session, user)
            if update:
                self._invalidate(user)
            self.libraries[user] = library
            return library

    async def _load_library(self, session, user) -> Library:
        # Cache the complete snapshot, not pages which can expire independently.
        first, total, pages = await self._fetch(session, user, "films/", _grid)
        films = first.copy()
        for start in range(2, min(_MAX_PAGES, pages) + 1, 4):
            chunk = await asyncio.gather(
                *(
                    self._fetch(session, user, f"films/page/{n}/", _grid)
                    for n in range(start, min(start + 4, _MAX_PAGES + 1, pages + 1))
                )
            )
            for rows, _, _ in chunk:
                films.update(rows)
        return Library(films, max(total, len(films)))

    async def diary_count(self, session, user, year):
        if self.snapshot:
            saved = await self.snapshot(user, "diary")
            if saved and "diary" in saved:
                return sum(
                    (entry.get("watched") or "").startswith(f"{year}-")
                    for _, entry in saved["diary"]
                )
        first, pages = await self._read(
            session, user, f"diary/for/{year}/", _diary_page
        )
        if pages == 1:
            return first
        last, _ = await self._read(
            session, user, f"diary/films/for/{year}/page/{pages}/", _diary_page
        )
        return first * (pages - 1) + last

    async def _fetch_batch(self, session, keys, series):
        cache = self.collections if series else self.credits
        # Identical requests share the same batch, including concurrent commands.
        async with self._locks[hash(tuple(keys)) % len(self._locks)], self._batch:
            keys = [key for key in keys if key not in cache]
            if not keys:
                return
            if series:
                values = " ".join(f"wd:{key}" for key in keys)
                query = _COLLECTIONS.replace("SERIES", values)
            else:
                values = " ".join(f'"{key}"' for key in keys)
                query = _CREDITS.replace("FILMS", values)
            for attempt in range(2):
                try:
                    data = await lookup(
                        session,
                        "Wikidata",
                        "https://query.wikidata.org/sparql",
                        params={"query": query, "format": "json"},
                    )
                    break
                except LookupUnavailable:
                    # A cold WDQS request may time out just before the result
                    # is cached upstream. Never retry a rate limit or a 404.
                    if attempt:
                        raise
                    await asyncio.sleep(0.5)
            rows = data.get("results", {}).get("bindings")
            if not isinstance(rows, list):
                raise commands.BadArgument("Couldn't read the film credits.")
            if series:
                groups = {key: set() for key in keys}
                for row in rows:
                    identifier = row["id"]["value"]
                    if identifier in groups:
                        groups[identifier].add(row["slug"]["value"])
                cache.update(groups)
                return
            details = {key: Credits() for key in keys}
            for row in rows:
                film = details.get(row["slug"]["value"])
                if film is None:
                    continue
                role = row["role"]["value"]
                name = row["name"]["value"]
                if role == "runtime":
                    if name.isdecimal() and 0 < int(name) < 1440:
                        film.runtime = min(film.runtime or int(name), int(name))
                elif role in {"actors", "directors", "genres", "series"}:
                    identifier = row["id"]["value"]
                    if re.fullmatch(r"Q\d+", identifier) and not name.startswith(
                        "http"
                    ):
                        getattr(film, role)[identifier] = name
            cache.update(details)
            if self.cache_path:
                await asyncio.to_thread(_disk_credits, self.cache_path, save=details)

    @overload
    async def metadata(self, session, keys, *, series: Literal[False] = False) -> dict[str, Credits]: ...

    @overload
    async def metadata(self, session, keys, *, series: Literal[True]) -> dict[str, set[str]]: ...

    async def metadata(
        self, session, keys, *, series: bool = False
    ) -> Mapping[str, Credits | set[str]]:
        cache = self.collections if series else self.credits
        missing = sorted(key for key in keys if key not in cache)
        if missing and not series and self.cache_path:
            stored = await asyncio.to_thread(_disk_credits, self.cache_path, missing)
            cache.update(stored)
            missing = [key for key in missing if key not in cache]
        batches = [
            missing[i : i + _BATCH_SIZE] for i in range(0, len(missing), _BATCH_SIZE)
        ]
        result = {key: cache[key] for key in keys if key in cache}
        for n in range(0, len(batches), 2):
            wave = batches[n : n + 2]
            failures = await asyncio.gather(
                *(self._fetch_batch(session, batch, series) for batch in wave),
                return_exceptions=True,
            )
            for batch in wave:
                result.update((key, cache[key]) for key in batch if key in cache)
            for error in failures:
                if isinstance(error, BaseException):
                    raise error
        return result

    async def published(self, session, user):
        try:
            return await self._read(session, user, "stats/", _published)
        except LookupUnavailable:
            return {}
        except commands.BadArgument:
            # Accounts without a published stats page use the watched grid.
            self.pages[user, "stats/"] = {}
            return {}

    async def _published_result(self, session, user, category, sort, summary):
        base = f"/csi/person/{user}/stats/"
        if category == "collections":
            groups = await self._read(
                session, user, base + "collections/", _published_collections
            )
            if groups:
                return _collection_rows(user, groups)
            return None
        order = "highest-rated" if sort == "rating" else "most-watched"

        def people(kind):
            return self._read(
                session,
                user,
                base + f"{kind}-{order}/p/0/?esiAllowUser=true",
                _published_people,
            )

        if category == "stats":
            # Use exactly the same published ranking as the directors command.
            # Missing auxiliary charts must not switch just one of them to Wikidata.
            directors = await people("directors")
            if not directors:
                return None
            try:
                genres = await self._read(session, user, base + "genres/", _genres)
            except commands.BadArgument:
                genres = []
            library = self.libraries.get(user)
            counts = {}
            if not library:
                try:
                    counts = await self._read(session, user, "", _ratings)
                except commands.BadArgument:
                    pass
            if library or not counts:
                library = library or await self.library(session, user)
                counts = Counter(
                    film.rating for film in library.films.values() if film.rating
                )
            return _summary(
                user,
                library.total if library else summary["films"],
                counts,
                f"{summary['hours']:,}h" if "hours" in summary else "",
                genres if isinstance(genres, list) else [],
                [p[0] for p in directors[:3]],
            )
        entries = await people(category)
        if entries:
            rows = [
                f"{n}. [{label(name, 70)}]({_SITE}{path}) · {score}"
                for n, (name, score, path) in enumerate(entries, 1)
            ]
            return _ranking(user, category, sort, rows)
        return None

    async def personal(self, session, user, category, sort="watched", *, ctx=None):
        user = user.casefold()
        saved = await self._saved_library(user)
        private = None
        if ctx and exports.is_direct(ctx):
            films = (
                [(slug, (f.title, f.rating)) for slug, f in saved.films.items()]
                if saved
                else []
            )
            view = await exports.personal(ctx, user, {"films": films}, "films")
            if view:
                combined = Library.from_snapshot(view)
                if combined != saved:
                    private = combined
        published = {} if private else await self.published(session, user)
        if "films" in published:
            try:
                result = await self._published_result(
                    session, user, category, sort, published
                )
                if result:
                    return result
            except commands.BadArgument:
                pass
        library = private or saved or await self.library(session, user)
        if not library.films:
            raise commands.BadArgument("No films found for this profile.")
        try:
            # Imported titles never go to metadata providers or a username cache.
            public_keys = saved.films if saved else {} if private else library.films
            details = await self.metadata(session, public_keys)
        except commands.BadArgument:
            if category != "stats":
                raise
            details = {}
        if category == "stats":
            return _stats(user, library, details)
        if category == "collections":
            series = {
                key: name
                for film in details.values()
                for key, name in film.series.items()
            }
            groups = await self.metadata(session, series, series=True)
            return _progress(user, library, series, groups)
        return _people(user, library, details, category, sort)

    async def server(self, ctx, category, metric="films"):
        if not ctx.guild:
            raise commands.NoPrivateMessage()
        members = {m.id: m for m in ctx.guild.members if not m.bot}
        records = await ctx.bot.pool.fetch(
            "SELECT user_id, letterboxd FROM accounts WHERE user_id = ANY($1::bigint[]) "
            "AND letterboxd IS NOT NULL ORDER BY user_id",
            list(members),
        )
        names = {}
        for record in records:
            name = record["letterboxd"].casefold()
            member = members.get(record["user_id"])
            if member and _USERNAME.fullmatch(name):
                names.setdefault(name, label(member.display_name, 40))
        if not names:
            raise commands.BadArgument("No linked Letterboxd accounts in this server.")
        year = dt.datetime.now(dt.timezone.utc).year
        session = ctx.session

        async def read(user):
            if category == "activity":
                return await self._read(session, user, "rss/", _activity)
            if category == "popular":
                return await self.library(session, user)
            if metric == "films":
                if library := await self._saved_library(user):
                    return library.total
                _, total, _ = await self._read(session, user, "films/", _grid)
                return total
            if metric == "diary":
                return await self.diary_count(session, user, year)
            published = await self.published(session, user)
            if "hours" in published:
                return published["hours"] * 60, False
            return await self.library(session, user)

        results = await asyncio.gather(
            *(read(user) for user in names), return_exceptions=True
        )
        data = {}
        for user, result in zip(names, results):
            if isinstance(result, commands.BadArgument):
                continue
            if isinstance(result, BaseException):
                raise result
            data[user] = result
        if not data:
            raise commands.BadArgument("Couldn't load any public Letterboxd profiles.")
        if category == "activity":
            return _feed(names, data)
        if category == "popular":
            return _popular(names, data)
        if metric == "hours":
            libraries = {u: v for u, v in data.items() if isinstance(v, Library)}
            keys = {key for library in libraries.values() for key in library.films}
            credits = await self.metadata(session, keys)
            for u, library in libraries.items():
                minutes, count = _duration(library, credits)
                if minutes or not library.total:
                    data[u] = minutes, count < library.total
                else:
                    del data[u]
        return _leaderboard(names, data, metric, year)


def _duration(library, details):
    runtimes = [
        details[key].runtime
        for key in library.films
        if key in details and details[key].runtime
    ]
    return sum(runtimes), len(runtimes)


def _hours(minutes):
    h, m = divmod(minutes, 60)
    return f"{h:,}h {m}m" if m else f"{h:,}h"


def _coverage(count, total):
    return f"{count:,}/{total:,} films" if count < total else ""


def _profile_title(user, heading):
    return f"[{label(user)}’s {heading}]({_SITE}/{user}/)"


def _summary(user, total, counts, hours, genres, directors, coverage=""):
    return StatsCard(
        user,
        total,
        tuple(counts.get(n, 0) for n in range(1, 11)),
        hours,
        tuple(genres),
        tuple(directors),
        coverage,
    )


def _stats(user, library, details):
    counts = Counter(film.rating for film in library.films.values() if film.rating)
    minutes, count = _duration(library, details)
    directors, _ = _rank_people(library, details, "directors", "watched")
    genres = Counter(
        name.removesuffix(" film").capitalize()
        for film in details.values()
        for name in film.genres.values()
    )
    hours = _hours(minutes) if minutes else ""
    return _summary(
        user,
        library.total,
        counts,
        hours,
        sorted(genres, key=lambda g: (-genres[g], g))[:3],
        [name for name, _, _ in directors[:3]],
        _coverage(count, library.total) if count else "",
    )


def _ranking(user, category, sort, rows, coverage=""):
    if not rows:
        raise commands.BadArgument(f"No {category} found for this profile.")
    order = "Highest rated" if sort == "rating" else "Most watched"
    footer = " · ".join(filter(None, (order, coverage)))
    return Results(_profile_title(user, category), rows, footer=footer)


def _average(ratings):
    rated = [r for r in ratings if r]
    return sum(rated) / (2 * len(rated)) if rated else 0


def _score(average: float) -> str:
    return f" · ★ {average:.2f}".rstrip("0").rstrip(".") if average else ""


def _rank_people(library, details, category, sort):
    scores = defaultdict(list)
    names = {}
    covered = 0
    for slug, film in details.items():
        people = getattr(film, category)
        covered += bool(people)
        names.update(people)
        for key in people:
            scores[key].append(library.films[slug].rating)
    ranked = []
    for key, ratings in scores.items():
        avg = _average(ratings)
        if sort == "rating" and not avg:
            continue
        count = len(ratings)
        order = (avg, sum(map(bool, ratings))) if sort == "rating" else (count, avg)
        ranked.append(
            (
                (-order[0], -order[1], names[key].casefold(), key),
                (names[key], count, avg),
            )
        )
    return [person for _, person in sorted(ranked)[:100]], covered


def _people(user, library, details, category, sort):
    ranked, covered = _rank_people(library, details, category, sort)
    rows = []
    for n, (name, count, avg) in enumerate(ranked, 1):
        films = f"{count:,} film{'s' if count != 1 else ''}"
        rows.append(f"{n}. **{label(name, 70)}** · {films}{_score(avg)}")
    return _ranking(user, category, sort, rows, _coverage(covered, library.total))


def _collection_rows(user, groups, coverage=""):
    if not groups:
        raise commands.BadArgument("No collections found for this profile.")
    ordered = sorted(
        groups.items(),
        key=lambda item: (
            item[1][1] == item[1][2],
            -item[1][1] / item[1][2],
            -item[1][1],
            item[1][0],
        ),
    )
    rows = []
    for path, (name, watched, total) in ordered:
        title = label(name.removesuffix(" Collection"), 85)
        if path.startswith("/films/in/"):
            title = f"[{title}]({_SITE}{path})"
        rows.append(f"**{watched}/{total}**  {title}")
    return Results(_profile_title(user, "collections"), rows, footer=coverage)


def _progress(user, library, series, groups):
    progress = {}
    for key, films in groups.items():
        seen = len(films.intersection(library.films))
        if seen and len(films) > 1:
            progress[key] = (series[key], seen, len(films))
    return _collection_rows(
        user, progress, _coverage(len(library.films), library.total)
    )


def _server_footer(names, data):
    if len(names) != len(data):
        return f"{len(data)} of {len(names)} profiles"
    return f"{len(names)} linked profile{'s' if len(names) != 1 else ''}"


def _leaderboard(names, data, metric, year):
    if not data:
        raise commands.BadArgument("No watch times found for this server.")
    titles = {
        "films": "Films watched",
        "diary": f"Diary entries in {year}",
        "hours": "Watch time",
    }
    rows = []

    def rank(user):
        value = data[user][0] if metric == "hours" else data[user]
        return -value, names[user].casefold()

    for n, user in enumerate(sorted(data, key=rank), 1):
        if metric == "hours":
            minutes, partial = data[user]
            value = _hours(minutes) + ("+" if partial else "")
        else:
            value = f"{data[user]:,}"
        rows.append(f"{n}. [{names[user]}]({_SITE}/{user}/) · **{value}**")
    return Results(titles[metric], rows, footer=_server_footer(names, data))


def _popular(names, data):
    titles = {}
    votes = defaultdict(list)
    for library in data.values():
        for slug, film in library.films.items():
            titles[slug] = film.title
            votes[slug].append(film.rating)
    if not votes:
        raise commands.BadArgument("No watched films found in this server.")
    rows = []
    averages = {slug: _average(ratings) for slug, ratings in votes.items()}

    def rank(slug):
        return -len(votes[slug]), -averages[slug], titles[slug].casefold(), slug

    for slug in sorted(votes, key=rank)[:100]:
        count = len(votes[slug])
        title = f"[{label(titles[slug], 70)}]({_SITE}/film/{slug}/)"
        viewers = f"{count:,} viewer{'s' if count != 1 else ''}"
        rows.append(f"{title} · {viewers}{_score(averages[slug])}")
    footer = _server_footer(names, data)
    if any(len(lib.films) < lib.total for lib in data.values()):
        footer += " · Partial lists"
    return Results(
        "Popular films",
        rows,
        footer=f"Ranked by viewers · {footer}",
        per_page=8,
    )


def _feed(names, data):
    entries = [(entry, user) for user, feed in data.items() for entry in feed]
    if not entries:
        raise commands.BadArgument("No recent Letterboxd activity in this server.")
    rows = []
    for entry, user in sorted(
        entries, key=lambda pair: pair[0].timestamp, reverse=True
    )[:100]:
        halves = int(float(entry.rating or 0) * 2)
        stars = "★" * (halves // 2) + "½" * (halves % 2)
        score = f"  {stars}" if stars else ""
        rows.append(
            f"**{names[user]}** {entry.action} [{label(entry.title, 70)}]({_SITE}{entry.path}){score} · <t:{entry.timestamp}:R>"
        )
    return Results(
        "Letterboxd activity", rows, footer=_server_footer(names, data), per_page=6
    )
