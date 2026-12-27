"""Resolve one user-selected song. Nothing in this module writes to Last.fm."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from urllib.parse import parse_qs, unquote_plus, urlsplit

import aiohttp
from discord.ext import commands

from utils import MediaConverter

from .charts import _lastfm_artist_name, _normalize_match
from .lyrics import SPOTIFY_TRACK_RE, YOUTUBE_HOSTS

_SPLIT = re.compile(r"\s+(?:-|–|—)\s+|\s*[|]\s*")
_SUFFIX = re.compile(
    r"\s*[\[(](?:official\s+)?(?:(?:music|lyric|lyrics)\s+)?(?:video|audio|visuali[sz]er|lyrics?|hd|4k)[\])]\s*$",
    re.I,
)
_NO_TRACK = "I couldn't match that song. Try `song | artist`."
_NO_LINK = (
    "Send a Last.fm, Spotify, SoundCloud or YouTube song link, or reply to a track."
)


@dataclass(frozen=True, slots=True)
class Song:
    artist: str
    title: str
    cover: str | None = None

    def __post_init__(self):
        if not all(
            s.strip() and len(s) <= 250 and s.isprintable()
            for s in (self.artist, self.title)
        ):
            raise commands.BadArgument(_NO_TRACK)


def _track_path(path: str) -> Song | None:
    parts = path.strip("/").split("/")
    if (
        len(parts) != 4
        or parts[0] != "music"
        or not all(parts)
        or parts[2].startswith("+")
        or parts[3].startswith("+")
    ):
        return None
    # Last.fm percent-escapes literal plus signs twice in some paths.
    return Song(
        *(
            unquote_plus(re.sub(r"%252[bB]", "%2B", p)).strip()
            for p in (parts[1], parts[3])
        )
    )


def _provider(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or parts.netloc.lower() != parts.hostname:
        return None
    host = parts.hostname
    if host in {"www.last.fm", "last.fm"} and _track_path(parts.path):
        return "lastfm"
    if host in YOUTUBE_HOSTS:
        return "youtube"
    if SPOTIFY_TRACK_RE.fullmatch(url):
        return "spotify"
    if host in {
        "soundcloud.com",
        "www.soundcloud.com",
        "m.soundcloud.com",
        "on.soundcloud.com",
    }:
        return "soundcloud"
    if host in {"spotify.link", "spotify.app.link", "spoti.fi"}:
        return "spotify_short"
    return None


def _component_links(components):
    for component in components:
        content = getattr(component, "content", "")
        if content.startswith("## ["):
            match = re.search(r"\]\((https?://(?:www\.)?last\.fm/music/\S+)\)", content)
            if match:
                yield match[1]
        yield from _component_links(getattr(component, "children", ()))


def message_link(message, bot_id: int) -> str:
    if message.author.id == bot_id:
        for url in _component_links(message.components):
            if _provider(url) == "lastfm":
                return url
    for url in MediaConverter.message_links(message):
        if _provider(url):
            return url
    raise commands.BadArgument(_NO_LINK)


def _score(left: str, right: str) -> float:
    return SequenceMatcher(
        None, _normalize_match(left), _normalize_match(right), autojunk=False
    ).ratio()


async def _search(bot, title: str, artist: str = "") -> tuple[float, Song] | None:
    params = {"method": "track.search", "track": title, "limit": 10}
    if artist:
        params["artist"] = artist
    data = await bot.lfm_get(params)
    rows = data.get("results", {}).get("trackmatches", {}).get("track") or []
    if isinstance(rows, dict):
        rows = [rows]
    best = None
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("name") or "").strip()
        by = (_lastfm_artist_name(row) or "").strip()
        if not name or not by:
            continue
        title_score = _score(title, name)
        if artist:
            artist_score = _score(artist, by)
            if artist_score < 0.7 or title_score < 0.7:
                continue
            score = (title_score + artist_score) / 2
        else:
            score = max(
                title_score,
                _score(title, f"{name} {by}"),
                _score(title, f"{by} {name}"),
            )
        if score >= 0.76 and (best is None or score > best[0]):
            best = (score, Song(by, name))
    return best


async def search_song(bot, query: str) -> Song:
    # An explicit separator also lets the song name itself contain a dash.
    parts = (
        [part.strip() for part in query.split("|", 1)]
        if "|" in query
        else _SPLIT.split(query, maxsplit=1)
    )
    if len(parts) == 1:
        result = await _search(bot, query)
    else:
        title, artist = parts
        if not title or not artist:
            raise commands.BadArgument(_NO_TRACK)
        # Prefer song - artist, but also accept a pasted artist — title.
        result = await _search(bot, title, artist)
        if not result or result[0] < 1:
            reverse = await _search(bot, artist, title)
            if reverse and (not result or reverse[0] > result[0]):
                result = reverse
    if not result:
        raise commands.BadArgument(_NO_TRACK)
    return result[1]


def _upload(title: str, author: str, cover: str | None) -> Song:
    author = re.sub(r"(?:\s*-\s*Topic|VEVO)$", "", author, flags=re.I).strip()
    title = _SUFFIX.sub("", title).strip()
    parts = _SPLIT.split(title, maxsplit=1)
    if len(parts) == 2 and all(parts):
        left, right = parts
        if author and _normalize_match(right) == _normalize_match(author):
            return Song(author, left, cover)
        if author and _normalize_match(left) == _normalize_match(author):
            return Song(
                author, _SUFFIX.sub("", right.split(" | ", 1)[0]).strip(), cover
            )
        return Song(left, right, cover)
    return Song(author, title, cover)


async def _soundcloud(session, url: str) -> Song:
    async with session.get(
        "https://soundcloud.com/oembed",
        params={"url": url, "format": "json"},
        allow_redirects=False,
        timeout=aiohttp.ClientTimeout(total=7),
    ) as response:
        if response.status != 200:
            raise commands.BadArgument("SoundCloud couldn't find that song.")
        data = await response.json(content_type=None)
    if not isinstance(data, dict):
        raise commands.BadArgument(_NO_TRACK)
    author = str(data.get("author_name") or "").strip()
    title = str(data.get("title") or "").strip()
    if author:
        title = title.removesuffix(f" by {author}")
    return _upload(title, author, data.get("thumbnail_url"))


async def from_link(cog, ctx, url: str) -> Song:
    provider = _provider(url)
    parts = urlsplit(url)
    if provider == "spotify_short" or parts.hostname == "on.soundcloud.com":
        if not provider or not re.fullmatch(r"/[A-Za-z0-9_-]+/?", parts.path):
            raise commands.BadArgument(_NO_LINK)
        # Expand only allowlisted short links; never follow arbitrary redirects.
        async with ctx.session.get(
            f"https://{parts.hostname}{parts.path}",
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=6),
        ) as response:
            url = response.headers.get("Location", "")
        expected = "spotify" if provider == "spotify_short" else "soundcloud"
        provider = _provider(url)
        if provider != expected or urlsplit(url).hostname == "on.soundcloud.com":
            raise commands.BadArgument("Please send the full song link.")
        parts = urlsplit(url)
    if provider == "spotify" and (match := SPOTIFY_TRACK_RE.fullmatch(url)):
        track = await cog._spotify_lyrics_track(ctx, match["id"])
        return Song(track.primary_artist or track.artist, track.title, track.cover)
    if provider == "lastfm" and (song := _track_path(parts.path)):
        return song
    if provider == "youtube":
        video = parse_qs(parts.query).get("v", [""])[0]
        if parts.hostname == "youtu.be" or parts.path.startswith(
            ("/shorts/", "/live/", "/embed/")
        ):
            video = parts.path.rstrip("/").rsplit("/", 1)[-1]
        if re.fullmatch(r"[\w-]{11}", video, re.ASCII):
            track = await cog._youtube_lyrics_track(
                ctx, f"https://www.youtube.com/watch?v={video}"
            )
            return _upload(track.title, track.artist, track.cover)
    if provider == "soundcloud":
        path = parts.path.strip("/")
        if re.fullmatch(r"[\w-]+/[\w-]+", path):
            return await _soundcloud(ctx.session, f"https://soundcloud.com/{path}")
    raise commands.BadArgument(_NO_LINK)


async def resolve(cog, ctx, query: str | None) -> Song:
    raw = (query or "").strip()
    if not raw:
        message = await MediaConverter.reply_message(ctx)
        if not message:
            raise commands.BadArgument(
                "Give me a song or reply to a track or song link."
            )
        raw = message_link(message, ctx.bot.user.id)
    try:
        async with asyncio.timeout(14):
            if raw.lower().startswith(("https://", "http://", "<http")):
                return await from_link(cog, ctx, raw.strip("<>"))
            if len(raw) > 250 or "://" in raw:
                raise commands.BadArgument(_NO_LINK)
            return await search_song(ctx.bot, raw)
    except (TimeoutError, aiohttp.ClientError, ValueError) as exc:
        raise commands.BadArgument("I couldn't look up that song right now.") from exc
