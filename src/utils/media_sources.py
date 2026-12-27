"""Resolve public shares that need more than a video extractor."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import parse_qs, parse_qsl, quote, urlencode, urljoin, urlsplit

import aiohttp
from bs4 import BeautifulSoup
from discord.ext import commands

from .errors import DownloadError
from .media_sites import SHARE_SITES, media_site, page_hosts
from .network import (
    REDIRECT_STATUSES,
    fetch_public_bytes,
    validate_connected_peer,
    validate_public_url,
)

RESOLVED_SITES = SHARE_SITES | {
    "pixiv",
    "threads",
    "giphy",
    "gyazo",
    "danbooru",
    "safebooru",
    "deviantart",
    "clippy",
    "streamja",
    "outplayed",
    "imgur",
    "peertube",
    "flickr",
    "xiaohongshu",
    "weibo",
    "bluesky",
    "reddit",
    "newgrounds",
    "9gag",
    "medal",
    "douyin",
}
_MAX_METADATA = 4 * 1024 * 1024
_NO_MEDIA = (
    "No public media was found. The post may be private, expired, or unavailable."
)


class UnsupportedShortLink(DownloadError):
    """Unrelated short links should not trigger noise in automatic channels."""


def media_suffix(data: bytes, mime: str, suffix: str) -> str:
    """Check actual file signatures, including octet-stream cloud downloads."""
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF89a", b"GIF87a")):
        return ".gif"
    if data.startswith(b"RIFF"):
        return {b"WEBP": ".webp", b"WAVE": ".wav", b"AVI ": ".avi"}.get(data[8:12], "")
    if data[4:8] == b"ftyp":
        if data[8:12] in (b"avif", b"avis"):
            return ".avif"
        if data[8:12] in (b"M4A ", b"M4B ") or mime == "audio/mp4" or suffix == ".m4a":
            return ".m4a"
        return ".mov" if data[8:12] == b"qt  " else ".mp4"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return ".webm" if b"webm" in data[:128] else ".mkv"
    if data.startswith(b"fLaC"):
        return ".flac"
    if data.startswith(b"OggS"):
        return ".ogg"
    if data.startswith(b"ID3"):
        return ".mp3"
    if len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224:
        return ".aac" if data[1] & 6 == 0 else ".mp3"
    return ""


async def expand_short_link(session: aiohttp.ClientSession, url: str) -> str:
    """Follow only recognized shorteners and check each hop before connecting."""
    try:
        async with asyncio.timeout(12):
            for _ in range(5):
                await validate_public_url(url, allow_http=False)
                async with session.get(url, allow_redirects=False) as response:
                    validate_connected_peer(response)
                    location = response.headers.get("Location")
                    if response.status not in REDIRECT_STATUSES or not location:
                        break
                    url = urljoin(url, location)
                    site = media_site(url)
                    if not site:
                        break
                    if site != "short":
                        await validate_public_url(url, allow_http=False)
                        return url
    except (
        ValueError,
        commands.CommandError,
        aiohttp.ClientError,
        TimeoutError,
    ) as exc:
        raise UnsupportedShortLink("I couldn't resolve that short link.") from exc
    raise UnsupportedShortLink(
        "That short link didn't lead to a supported public media post."
    )


async def resolve_instagram_share(session: aiohttp.ClientSession, url: str) -> str:
    """Resolve a share token to a post, without following arbitrary redirects."""
    origin = "https://www.instagram.com"
    share = origin + urlsplit(url).path
    error = "I couldn't open that Instagram share. Send the post or reel link instead."
    try:
        async with asyncio.timeout(10):
            await validate_public_url(
                share, allowed_hosts={"www.instagram.com"}, allow_http=False
            )
            # Instagram serves a 200 error page to the default desktop user agent.
            async with session.head(
                share, headers={"User-Agent": "Mozilla/5.0"}, allow_redirects=False
            ) as response:
                validate_connected_peer(response, allow_missing_peer=True)
                location = response.headers.get("Location", "")
                target = urlsplit(urljoin(share, location))
    except (ValueError, commands.CommandError, aiohttp.ClientError, TimeoutError) as exc:
        raise DownloadError(error) from exc

    if (
        response.status not in REDIRECT_STATUSES
        or target.scheme != "https"
        or target.netloc.lower() not in {"instagram.com", "www.instagram.com"}
        or target.path.lower().startswith("/share/")
    ):
        raise DownloadError(error)
    post = re.fullmatch(
        r"/(?:[\w.]{1,30}/)?(p|reels?|tv)/([\w-]{5,64})/?",
        target.path,
        re.ASCII,
    )
    if not post:
        raise DownloadError(error)
    kind, shortcode = post.groups()
    return f"{origin}/{'reel' if kind == 'reels' else kind}/{shortcode}/"


def cloud_url(site: str, url: str) -> str:
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query))
    if site == "google_drive":
        match = re.search(r"/d/([\w-]+)", parts.path)
        file_id = match[1] if match else query.get("id")
        if not file_id:
            raise DownloadError("Please link to a single public Google Drive file.")
        params = {"id": file_id, "export": "download", "confirm": "t"}
        if "resourcekey" in query:
            params["resourcekey"] = query["resourcekey"]
        return "https://drive.usercontent.google.com/download?" + urlencode(params)
    if site == "dropbox":
        query.pop("raw", None)
        query["dl"] = "1"
    else:
        query["download"] = "1"
    return parts._replace(scheme="https", query=urlencode(query), fragment="").geturl()


def _gallery(text: str, site: str, url: str) -> list[str]:
    """Only take items from this post, never unrelated images in a feed."""
    if site == "imgur" and '"album_images":' in text:
        album, _ = json.JSONDecoder().raw_decode(
            text.split('"album_images":', 1)[1].lstrip()
        )
        if album:
            images = []
            for item in album["images"]:
                ext = ".mp4" if item.get("has_sound") else item["ext"]
                if re.fullmatch(r"\w+", item["hash"]) and ext in {
                    ".gif",
                    ".mp4",
                    ".jpg",
                    ".jpeg",
                    ".png",
                    ".webp",
                }:
                    images.append(f"https://i.imgur.com/{item['hash']}{ext}")
            return images
    if site == "xiaohongshu" and "__INITIAL_STATE__" in text:
        state = text.split("__INITIAL_STATE__", 1)[1].split("=", 1)[1].lstrip()
        state = re.sub(r":\s*undefined(?=[,}])", ":null", state)
        notes = json.JSONDecoder().raw_decode(state)[0]["note"]["noteDetailMap"]
        note = notes[urlsplit(url).path.rstrip("/").split("/")[-1]]["note"]
        if note.get("type") != "video":
            return [
                image["urlDefault"].replace("http://", "https://", 1)
                for image in note["imageList"]
            ]
        return []
    soup = BeautifulSoup(text, "html.parser")
    if site == "safebooru":
        original = soup.select_one('a[href*="/images/"], #image')
        if original:
            return [urljoin(url, str(original.get("href") or original.get("src")))]
    if site == "danbooru":
        tag = soup.select_one("[data-file-url]")
        if tag and tag.get("data-file-url"):
            return [urljoin(url, str(tag["data-file-url"]))]
    # A missing clip can still have og:image set to the website's logo.
    for tag in soup.select(
        'video[src], video source[src], meta[property="og:video:secure_url"], meta[property="og:video"], meta[property="og:video:url"], meta[name="twitter:player:stream"]'
    ):
        value = str(tag.get("src") or tag.get("content") or "")
        if value and not re.search(r"\.(?:m3u8|mpd)(?:\?|$)", value):
            return [urljoin(url, value)]
    if site in {"clippy", "streamja", "outplayed", "medal"}:
        return []
    if site == "flickr":
        original = soup.select_one('link[rel="image_src"]')
        if original and original.get("href"):
            return [urljoin(url, str(original["href"]))]
    for tag in soup.select('meta[property="og:image"], meta[name="twitter:image"]'):
        value = str(tag.get("content") or "")
        if value and not re.search(
            r"(?:/logo/|/favicon|/default[-_.]|/assets/|/static/)", value
        ):
            return [urljoin(url, value)]
    return []


async def _json(session: aiohttp.ClientSession, url: str) -> Any:
    result = await fetch_public_bytes(
        session,
        url,
        max_bytes=_MAX_METADATA,
        allowed_hosts={urlsplit(url).hostname or ""},
        allowed_content_prefixes=("application/json", "text/json", "text/plain"),
    )
    return json.loads(result.data)


async def _api_media(session: aiohttp.ClientSession, site: str, url: str) -> list[str]:
    parts = urlsplit(url)
    identifier = parts.path.rstrip("/").split("/")[-1]
    if site == "gyazo":
        info = await _json(
            session, "https://api.gyazo.com/api/oembed?" + urlencode({"url": url})
        )
        return [info["url"]] if info.get("url") else []
    if site == "flickr":
        info = await _json(
            session,
            "https://www.flickr.com/services/oembed/?"
            + urlencode({"format": "json", "url": url}),
        )
        return [info["url"]] if info.get("type") == "photo" and info.get("url") else []
    if site == "danbooru":
        info = await _json(
            session, f"https://{parts.hostname}/posts/{int(identifier)}.json"
        )
        return [info["file_url"]] if info.get("file_url") else []
    if site == "bluesky":
        actor = parts.path.split("/")[2]
        params = urlencode(
            {
                "uri": f"at://{actor}/app.bsky.feed.post/{identifier}",
                "depth": 0,
                "parentHeight": 0,
            }
        )
        info = await _json(
            session,
            f"https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?{params}",
        )
        embed = info["thread"]["post"]["embed"]
        media = embed.get("media", embed)
        return [image["fullsize"] for image in media.get("images", [])]
    if site == "reddit" and parts.path.startswith("/gallery/"):
        info = await _json(
            session,
            f"https://www.reddit.com/comments/{quote(identifier)}.json?raw_json=1",
        )
        post = info[0]["data"]["children"][0]["data"]
        items = []
        for image in post["gallery_data"]["items"]:
            data = post["media_metadata"][image["media_id"]]["s"]
            items.append(data.get("gif") or data.get("mp4") or data["u"])
        return items
    if site == "weibo" and re.fullmatch(r"\w+", identifier):
        info = await _json(
            session,
            "https://weibo.com/ajax/statuses/show?" + urlencode({"id": identifier}),
        )
        if info.get("page_info", {}).get("type") == "video":
            return []
        return [info["pic_infos"][i]["large"]["url"] for i in info.get("pic_ids", [])]
    if site == "peertube":
        info = await _json(
            session, f"https://{parts.hostname}/api/v1/videos/{identifier}"
        )
        if info.get("isLive"):
            raise DownloadError("Live streams cannot be downloaded.")
        files = info.get("files", []) + [
            file
            for playlist in info.get("streamingPlaylists", [])
            for file in playlist.get("files", [])
        ]
        for file in sorted(files, key=lambda x: x["resolution"]["id"], reverse=True):
            if 0 < file["resolution"]["id"] <= 1080 and file.get("fileUrl"):
                return [file["fileUrl"]]
    return []


async def resolve_media(
    session: aiohttp.ClientSession, site: str, url: str
) -> list[str]:
    """Resolve posts for which a video-only extractor would miss the original."""
    parts = urlsplit(url)
    if site in SHARE_SITES:
        return [cloud_url(site, url)]
    if site == "giphy" and not parts.path.startswith("/clips/"):
        gif_id = parts.path.rstrip("/").rsplit("/", 1)[-1].split("-")[-1]
        if re.fullmatch(r"[a-zA-Z0-9]+", gif_id):
            return [f"https://media.giphy.com/media/{gif_id}/giphy.gif"]
        raise DownloadError("Invalid GIPHY link.")
    if site == "newgrounds" and not parts.path.startswith("/art/view/"):
        return []
    if site == "reddit" and not parts.path.startswith("/gallery/"):
        return []
    if site == "douyin" and "/note/" not in parts.path:
        return []
    if site == "medal" and parts.path.startswith("/games/"):
        return []
    handled = {"gyazo", "flickr", "bluesky", "danbooru", "reddit", "weibo", "peertube"}
    errors = (
        commands.CommandError,
        aiohttp.ClientError,
        TimeoutError,
        ValueError,
        LookupError,
        TypeError,
        AttributeError,
        RecursionError,
    )
    if site in handled:
        try:
            async with asyncio.timeout(10):
                items = await _api_media(session, site, url)
                if items:
                    return items
        except DownloadError:
            raise
        except errors:
            pass
        if site == "peertube":
            raise DownloadError("No downloadable public PeerTube file was found.")
        if site in {"bluesky", "reddit", "weibo"}:
            return []
    try:
        async with asyncio.timeout(15):
            page = await fetch_public_bytes(
                session,
                parts._replace(scheme="https").geturl(),
                max_bytes=_MAX_METADATA,
                allowed_hosts=page_hosts(parts.hostname or ""),
                allowed_content_prefixes=("text/html", "application/xhtml+xml"),
                headers={"User-Agent": "Discordbot/2.0", "Accept": "text/html"},
            )
            text = page.data.decode("utf-8", errors="replace")
            items = await asyncio.to_thread(_gallery, text, site, page.url)
            if items:
                return items
    except errors:
        pass
    if site in {"imgur", "flickr", "xiaohongshu", "9gag", "medal", "douyin"}:
        return []
    raise DownloadError(_NO_MEDIA)
