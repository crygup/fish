from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

import pycountry
from bs4 import BeautifulSoup
from cachetools import TTLCache
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils.discovery import Results, label, lookup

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
