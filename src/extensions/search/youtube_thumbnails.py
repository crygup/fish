from __future__ import annotations

import asyncio
import re
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

import aiohttp
from discord.ext import commands
from PIL import Image, ImageChops, ImageOps, ImageStat

from utils.network import PublicTCPConnector, read_bounded_response

_ID = r"[A-Za-z0-9_-]{11}"
_HOSTS = {
    "youtube.com",
    "www.youtube.com",
    "m.youtube.com",
    "music.youtube.com",
    "youtube-nocookie.com",
    "www.youtube-nocookie.com",
}


def video_id(value: str) -> str | None:
    value = value.strip().removeprefix("<").removesuffix(">")
    if re.fullmatch(_ID, value):
        return value
    try:
        url = urlsplit(value if "://" in value else "https://" + value)
    except ValueError:
        return None
    if url.scheme not in {"https", "http"} or url.netloc.lower() != url.hostname:
        return None
    parts = url.path.strip("/").split("/")
    if url.hostname in {"youtu.be", "www.youtu.be"} and len(parts) == 1:
        key = parts[0]
    elif url.hostname in _HOSTS and parts == ["watch"]:
        key = parse_qs(url.query).get("v", [""])[0]
    elif (
        url.hostname in _HOSTS
        and len(parts) == 2
        and parts[0] in {"shorts", "embed", "live", "v"}
    ):
        key = parts[1]
    else:
        return None
    return key if re.fullmatch(_ID, key) else None


async def _get(session: aiohttp.ClientSession, url: str, mime: str) -> bytes:
    try:
        async with session.get(url, allow_redirects=False) as response:
            if response.status == 200 and response.content_type == mime:
                return await read_bounded_response(response, 3 * 1024 * 1024)
    except (aiohttp.ClientError, TimeoutError, commands.BadArgument):
        pass
    return b""


async def _primary(session: aiohttp.ClientSession, key: str) -> bytes:
    for size in ("maxresdefault", "sddefault", "hqdefault"):
        image = await _get(
            session, f"https://i.ytimg.com/vi/{key}/{size}.jpg", "image/jpeg"
        )
        if image:
            return image
    return b""


async def _alternates(session: aiohttp.ClientSession, key: str) -> list[bytes]:
    # Search cards can expose one signed test variant per impression. The
    # numbered 1.jpg, 2.jpg and 3.jpg files are video frames, not variants.
    pattern = re.compile(
        rb'"url":"(https://i\d?\.ytimg\.com/vi/'
        + key.encode()
        + rb'/\w+_custom_([123])\.jpg(?:\?[^"\s]{1,2048})?)","width":(\d{1,5})'
    )

    async def lookup() -> bytes:
        return await _get(
            session, f"https://www.youtube.com/results?search_query={key}", "text/html"
        )

    variants: dict[bytes, tuple[int, str]] = {}

    def collect(page: bytes) -> None:
        for raw, slot, width in pattern.findall(page):
            if slot not in variants or int(width) > variants[slot][0]:
                variants[slot] = int(width), raw.decode(errors="replace").replace(
                    r"\u0026", "&"
                )

    collect(await lookup())
    if not variants:
        return []
    for page in await asyncio.gather(*(lookup() for _ in range(3 - len(variants)))):
        collect(page)
    return await asyncio.gather(
        *(_get(session, url, "image/jpeg") for _, url in variants.values())
    )


def _distinct(images: list[bytes]) -> list[bytes]:
    # Compare small, center-cropped previews so resized and letterboxed
    # copies of the default thumbnail don't appear twice. Send original bytes.
    previews: list[tuple[int, Image.Image, bytes]] = []
    for data in images:
        if not data:
            continue
        try:
            with Image.open(BytesIO(data), formats=["JPEG"]) as image:
                if image.width <= 120 or image.width * image.height > 9_000_000:
                    continue
                width = image.width
                image.draft("RGB", (96, 54))
                preview = ImageOps.fit(image.convert("RGB"), (64, 36))
        except (OSError, Image.DecompressionBombError):
            continue
        for index, (old_width, old, _) in enumerate(previews):
            difference = ImageStat.Stat(ImageChops.difference(preview, old))
            if max(difference.mean) < 3:
                if width > old_width:
                    previews[index] = width, preview, data
                break
        else:
            previews.append((width, preview, data))
    return [data for _, _, data in previews[:3]]


async def thumbnails(key: str) -> list[bytes]:
    # Keep public searches separate from the bot's cookies and playback sessions.
    async with aiohttp.ClientSession(
        connector=PublicTCPConnector(),
        cookie_jar=aiohttp.DummyCookieJar(),
        timeout=aiohttp.ClientTimeout(total=3),
    ) as session:
        primary, variants = await asyncio.gather(
            _primary(session, key), _alternates(session, key)
        )
    return await asyncio.to_thread(_distinct, [primary, *variants])
