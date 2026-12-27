from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
import discord
import pycountry
from bs4 import BeautifulSoup
from cachetools import TTLCache
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils.discovery import Results, label, lookup
from utils.paginator import LayoutPager

if TYPE_CHECKING:
    from extensions.context import Context

_WATCH_QUERY = """query WhereWatch($country: Country!, $search: String!) {
 popularTitles(country:$country, first: 5, filter:{searchQuery:$search}) {
  edges {node {__typename
   ... on Movie {
    content(country:$country, language:"en") {title fullPath originalReleaseYear posterUrl(profile:S332, format:JPG)}
    offers(country:$country, platform:WEB) {monetizationType standardWebURL package{clearName}}
   }
   ... on Show {
    content(country:$country, language:"en") {title fullPath originalReleaseYear posterUrl(profile:S332, format:JPG)}
    offers(country:$country, platform:WEB) {monetizationType standardWebURL package{clearName}}
   }
  }}
 }
}"""
_WATCH_CACHE = TTLCache[tuple[str, str], list[dict[str, Any]]](maxsize=120, ttl=1800)
_ACTORS = TTLCache[str, Results](maxsize=60, ttl=3600)
_TMDB = "https://www.themoviedb.org"
_POSTERS = TTLCache[str, tuple[str, tuple[str, ...]]](maxsize=256, ttl=21600)
_POSTER_LOCKS = [asyncio.Lock() for _ in range(8)]
_TITLE_PATH = re.compile(r"/(?:movie|tv)/[0-9]+(?:-[\w-]+)?")
_FILM_LINK = re.compile(
    r"(?:https?://(?:www\.|embed\.)?letterboxd\.com)?/(?:[\w-]+/)?film/([\w-]+)(?:/.*)?",
    re.I,
)
_POSTER_QUERY = (
    "Movie or TV title, optionally with a year, or an IMDb, Letterboxd or TMDB link."
)


def _title_path(body: str) -> str:
    dom = BeautifulSoup(body, "lxml")
    for link in dom.select(
        'a[data-media-type="movie"][href], a[data-media-type="tv"][href]'
    ):
        path = str(link["href"]).split("?")[0]
        if link.get("data-media-adult") != "true" and _TITLE_PATH.fullmatch(path):
            return path
    raise commands.BadArgument("No movie or show found. Try the title and year.")


def _letterboxd_path(body: str) -> str:
    dom = BeautifulSoup(body, "lxml")
    # Miniseries can have an empty movie ID but link to the correct TV entry.
    for link in dom.select('a[href*="themoviedb.org/"]'):
        match = re.fullmatch(
            r"https?://(?:www\.)?themoviedb\.org(/(?:movie|tv)/[0-9]+)/?(?:\?.*)?",
            str(link["href"]),
        )
        if match:
            return match[1]
    if dom.body:
        path = f"/{dom.body.get('data-tmdb-type')}/{dom.body.get('data-tmdb-id')}"
        if _TITLE_PATH.fullmatch(path):
            return path
    raise commands.BadArgument("No poster gallery found for that Letterboxd title.")


def _poster_gallery(body: str) -> tuple[str, tuple[str, ...]]:
    dom = BeautifulSoup(body, "lxml")
    title = dom.select_one("title")
    name = title.get_text(strip=True).rsplit(" - Posters", 1)[0] if title else "Poster"
    name = re.sub(r"\(TV (?:Mini )?Series (\d{4})\)$", r"(\1)", name)
    originals = dict.fromkeys(
        str(link["href"])
        for link in dom.select('a[href*="/original/"]')
        if link.select_one("img.poster")
        and re.fullmatch(
            r"https://image\.tmdb\.org/t/p/original/[\w-]+\.(?:jpg|jpeg|png|webp)",
            str(link["href"]),
            re.I,
        )
    )
    if not originals:
        raise commands.BadArgument("No posters found for that title.")
    return label(name), tuple(originals)


async def _location(session: aiohttp.ClientSession, url: str) -> str:
    """Read a canonical path from a fixed service, never follow an arbitrary redirect."""
    try:
        async with session.head(
            url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=6)
        ) as response:
            if response.status == 429:
                raise commands.BadArgument(
                    "Too many poster lookups. Try again in a minute."
                )
            if response.status == 200:
                return url
            if response.status in (301, 302, 303, 307, 308):
                return response.headers.get("Location", "").split("?")[0]
    except (aiohttp.ClientError, TimeoutError):
        pass
    raise commands.BadArgument("Couldn't resolve that title link.")


async def _imdb_path(session: aiohttp.ClientSession, imdb: str) -> str:
    query = (
        f'SELECT ?movie ?tv WHERE {{ ?item wdt:P345 "{imdb}" . '
        "OPTIONAL { ?item wdt:P4947 ?movie } OPTIONAL { ?item wdt:P4983 ?tv } } LIMIT 3"
    )
    try:
        async with asyncio.timeout(4):
            data = await lookup(
                session,
                "Wikidata",
                "https://query.wikidata.org/sparql",
                params={"query": query, "format": "json"},
            )
        for row in data["results"]["bindings"]:
            for kind in ("movie", "tv"):
                number = row.get(kind, {}).get("value", "")
                if re.fullmatch(r"[0-9]+", number):
                    return f"/{kind}/{number}"
    except (TimeoutError, commands.BadArgument, KeyError, TypeError):
        pass
    # Newly released films may already be linked on Letterboxd.
    return await _location(session, f"https://embed.letterboxd.com/imdb/{imdb}/")


async def _resolve_poster_path(session: aiohttp.ClientSession, query: str) -> str:
    if short := re.fullmatch(r"https?://(?:www\.)?boxd\.it/([a-z0-9]+)/?", query, re.I):
        query = await _location(session, "https://boxd.it/" + short[1])
    elif imdb := re.fullmatch(
        r"(?:https?://(?:(?:www|m)\.)?imdb\.com/title/)?(tt[0-9]{5,12})(?:/.*)?",
        query,
        re.I,
    ):
        query = await _imdb_path(session, imdb[1].lower())

    if film := _FILM_LINK.fullmatch(query):
        body = await lookup(
            session,
            "Letterboxd",
            f"https://embed.letterboxd.com/film/{film[1]}/",
            html=True,
        )
        return await asyncio.to_thread(_letterboxd_path, body)
    if direct := re.fullmatch(
        r"(?:https?://(?:www\.)?themoviedb\.org)?(/(?:movie|tv)/\d+[-\w]*)(?:/images/posters)?/?",
        query,
        re.I,
    ):
        return direct[1]
    if "://" in query or len(query) > 200:
        raise commands.BadArgument(
            "Use a movie or show title, or an IMDb, Letterboxd or TMDB title link."
        )
    body = await lookup(
        session,
        "TMDB",
        _TMDB + "/search",
        params={"query": re.sub(r"\((\d{4})\)$", r"\1", query), "language": "en-US"},
        html=True,
    )
    return await asyncio.to_thread(_title_path, body)


async def _movie_posters(ctx: Context, query: str):
    query = " ".join(query.strip().strip("<>").split())
    if not query or len(query) > 2048:
        raise commands.BadArgument("Provide a movie or show title or link.")
    # Drop tracking parameters but keep case-sensitive Letterboxd short codes.
    if "://" in query:
        query = re.split("[?#]", query, 1)[0].rstrip("/")
        key = query
    else:
        key = query.casefold()
    async with _POSTER_LOCKS[hash(key) % len(_POSTER_LOCKS)]:
        if cached := _POSTERS.get(key):
            return cached
        path = await _resolve_poster_path(ctx.session, query)
        # Numeric IDs and title searches can point to the same gallery.
        canonical = path.split("-", 1)[0]
        if cached := _POSTERS.get(canonical):
            _POSTERS[key] = cached
            return cached
        if path == canonical:
            location = await _location(
                ctx.session, _TMDB + path + "/images/posters?language=en-US"
            )
            path = urlsplit(location).path.removesuffix("/images/posters")
            if not _TITLE_PATH.fullmatch(path) or path.split("-", 1)[0] != canonical:
                raise commands.BadArgument(
                    "Couldn't verify the poster gallery for that title."
                )
        body = await lookup(
            ctx.session,
            "TMDB",
            _TMDB + path + "/images/posters",
            params={"language": "en-US"},
            html=True,
        )
        result = await asyncio.to_thread(_poster_gallery, body)
        _POSTERS[key] = _POSTERS[canonical] = result
        return result


class PosterPages:
    def __init__(self, title: str, urls: tuple[str, ...]):
        self.title = title
        self.urls = urls

    def get_max_pages(self) -> int:
        return len(self.urls)

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        url = self.urls[page_number]
        return [
            discord.ui.TextDisplay(f"## {self.title}"),
            discord.ui.MediaGallery(discord.MediaGalleryItem(url)),
        ]


def _country_query(value: str) -> tuple[str, str]:
    value = " ".join(value.split())
    match = re.fullmatch(
        r"(.+?)\s+(?:(?:--?country\s+)([a-zA-Z]{2})|([A-Z]{2}))", value
    )
    if not match:
        return "US", value
    code = (match[2] or match[3]).upper()
    if code == "UK":
        code = "GB"
    if not pycountry.countries.get(alpha_2=code):
        if not match[2]:
            return "US", value
        raise commands.BadArgument(
            "Use a two-letter country code such as US, GB, DE or CA."
        )
    return code, match[1]


def _provider_pages(offers: list[dict[str, Any]]) -> list[str]:
    groups: dict[str, dict[str, str]] = {}
    for offer in offers:
        name = (offer.get("package") or {}).get("clearName")
        if not name:
            continue
        providers = groups.setdefault(offer["monetizationType"], {})
        url = offer.get("standardWebURL") or ""
        if (
            not providers.get(name)
            and len(url) <= 2000
            and re.fullmatch(r"https?://[\w.-]+/[^\s<>\\]*", url)
        ):
            providers[name] = url
        else:
            providers.setdefault(name, "")

    pages = []
    page = ""
    for key, heading in (
        ("FLATRATE", "Stream"),
        ("FREE", "Free"),
        ("ADS", "With ads"),
        ("RENT", "Rent"),
        ("BUY", "Buy"),
    ):
        prefix = f"**{heading}** · "
        separator = ("\n" if page else "") + prefix
        for name, url in sorted(groups.get(key, {}).items()):
            text = label(name, 80)
            provider = f"[{text}](<{url}>)" if url else text
            # Keep each link intact and reserve room for the title and footer.
            if len(page) + len(separator) + len(provider) > 3200:
                pages.append(page)
                page = ""
                separator = prefix
            page += separator + provider
            separator = ", "
    if page:
        pages.append(page)
    return pages or ["No streaming, rental or purchase options listed in this region."]


def _actor_url(html: str) -> str:
    dom = BeautifulSoup(html, "html.parser")
    for item in dom.select('a.result[data-media-type="person"][href]'):
        path = str(item["href"]).split("?")[0]
        if re.fullmatch(r"/person/\d+[-\w]*", path):
            return _TMDB + path
    raise commands.BadArgument("No actors found on TMDB. Try a full name.")


def _filmography(html: str, url: str) -> Results:
    dom = BeautifulSoup(html, "html.parser")
    header = dom.select_one("h2 a")
    if not header:
        raise commands.BadArgument("TMDB couldn't load that actor's profile.")
    name = label(header.get_text(strip=True))
    bio = dom.select_one("div.biography p")
    details = label(bio.get_text(" ", strip=True), 370) if bio else ""
    credits = {}
    for row in dom.select('table[data-department="Acting"] table.credit_group tr'):
        link = row.select_one("td.role a[href]")
        if not link:
            continue
        match = re.match(r"^/(movie|tv)/(\d+)", str(link["href"]))
        if not match:
            continue
        year = row.select_one(".year")
        role = row.select_one(".character")
        title = label(link.get_text(" ", strip=True), 75)
        date = year.get_text(strip=True) if year else ""
        part = " as " + label(role.get_text(" ", strip=True), 55) if role else ""
        if title:
            credits.setdefault(
                match[0],
                (not date.isdecimal(), f"{date} · [{title}]({_TMDB}{match[0]}){part}"),
            )
    rows = [line for _, line in sorted(credits.values(), key=lambda entry: entry[0])]
    if not rows and not details:
        raise commands.BadArgument("No acting credits found for that name.")
    return Results(
        f"[{name}]({url})",
        rows,
        details=details,
        footer=f"{len(rows):,} acting credits · TMDB",
        per_page=8,
    )


async def _watch_titles(ctx: Context, country: str, title: str) -> list[dict[str, Any]]:
    key = country, title.casefold()
    if key not in _WATCH_CACHE:
        payload = await lookup(
            ctx.session,
            "JustWatch",
            "https://apis.justwatch.com/graphql",
            method="POST",
            json={
                "query": _WATCH_QUERY,
                "variables": {"country": country, "search": title},
            },
        )
        edges = ((payload.get("data") or {}).get("popularTitles") or {}).get(
            "edges"
        ) or []
        _WATCH_CACHE[key] = [
            edge["node"]
            for edge in edges
            if ((edge.get("node") or {}).get("content") or {}).get("title")
        ]
    return _WATCH_CACHE[key]


class Screen(Cog):
    @commands.hybrid_command(name="poster")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(query=_POSTER_QUERY)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def poster(self, ctx: Context, *, query: str) -> None:
        """View a full-size movie or TV show poster."""
        async with ctx.typing():
            title, urls = await _movie_posters(ctx, query)
            await LayoutPager(PosterPages(title, urls[:1]), ctx=ctx).start()

    @commands.hybrid_command(name="posters")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(query=_POSTER_QUERY)
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def posters(self, ctx: Context, *, query: str) -> None:
        """Browse alternate posters for a movie or TV show."""
        async with ctx.typing():
            title, urls = await _movie_posters(ctx, query)
            await LayoutPager(PosterPages(title, urls), ctx=ctx).start()

    @commands.hybrid_command(name="actor")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(name="Actor's full name, or a TMDB person link")
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def actor(self, ctx: Context, *, name: str) -> None:
        """Show an actor's biography, filmography and TV credits."""
        async with ctx.typing():
            key = name.strip().casefold()[:140]
            if key not in _ACTORS:
                direct = re.fullmatch(
                    r"https?://(?:www\.)?themoviedb\.org(/person/\d+[-\w]*)/?(?:\?.*)?",
                    key,
                )
                if direct:
                    url = _TMDB + direct[1]
                else:
                    html = await lookup(
                        ctx.session,
                        "TMDB",
                        _TMDB + "/search/person",
                        html=True,
                        params={"query": key, "language": "en-US"},
                    )
                    url = await asyncio.to_thread(_actor_url, html)
                html = await lookup(
                    ctx.session, "TMDB", url, params={"language": "en-US"}, html=True
                )
                _ACTORS[key] = await asyncio.to_thread(_filmography, html, url)
            await _ACTORS[key].send(ctx)

    @commands.hybrid_command(
        name="wherewatch",
        aliases=("wheretowatch", "wherestreaming", "streaming"),
        extras={"usage": "<title> [country code]"},
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        query="Movie or show, optional year and country code. Example: Dune 2021 GB (default US)"
    )
    @commands.cooldown(1, 4, commands.BucketType.user)
    async def wherewatch(self, ctx: Context, *, query: str) -> None:
        """Find where to stream, rent or buy a movie or series. Defaults to US."""
        country, search = _country_query(query)
        title, _, year = search.rpartition(" ")
        if not title or not re.fullmatch(r"(?:19|20)\d{2}", year):
            title, year = search, ""
        if not title or len(title) > 150:
            raise commands.BadArgument(
                "Enter a movie or series name up to 150 characters."
            )
        async with ctx.typing():
            hits = await _watch_titles(ctx, country, title)
            if year:
                # A trailing year can be part of the title (Blade Runner 2049).
                dated = [
                    item
                    for item in hits
                    if str(item["content"].get("originalReleaseYear")) == year
                ]
                exact = [
                    item
                    for item in hits
                    if item["content"]["title"].casefold() == search.casefold()
                ]
                if not exact and not dated:
                    exact = [
                        item
                        for item in await _watch_titles(ctx, country, search)
                        if item["content"]["title"].casefold() == search.casefold()
                    ]
                hits = exact or dated
            if not hits:
                raise commands.BadArgument(
                    f"No matching title on JustWatch for {country}. Check the spelling, year or region."
                )
            match = min(
                hits,
                key=lambda hit: hit["content"]["title"].casefold() != title.casefold(),
            )
            content = match["content"]
            name = label(content["title"])
            path = content.get("fullPath") or ""
            if re.fullmatch(r"/[\w/-]+", path):
                name = f"[{name}](https://www.justwatch.com{path})"
            kind = "TV series" if match["__typename"] == "Show" else "Movie"
            date = content.get("originalReleaseYear")
            poster = content.get("posterUrl") or ""
            await Results(
                f"{name} ({date})" if date else name,
                _provider_pages(match.get("offers") or []),
                thumbnail=(
                    f"https://images.justwatch.com{poster}"
                    if poster.startswith("/poster/")
                    else ""
                ),
                footer=f"{kind} · {country}",
                per_page=1,
            ).send(ctx)
