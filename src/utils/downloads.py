from __future__ import annotations

import asyncio
import glob
import html as html_lib
import json
import mimetypes
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, closing
from io import BufferedReader, BytesIO
from typing import TYPE_CHECKING, Any, Optional, cast
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import aiohttp
import discord
from bs4 import BeautifulSoup
from discord.ext import commands

from utils.ffmpeg import FILE_INPUT

from .errors import DownloadError
from .functions import to_image, to_thread
from .hosted_media import MediaItem, MediaPost, media_footer, upload_limit
from .media_edits import MediaEdit
from .media_sites import (
    AUDIO_SUFFIXES,
    DIRECT_MEDIA_HOSTS,
    DISCORD_MEDIA_HOSTS,
    MEDIA_SUFFIXES,
    is_audio_source,
    is_direct_media,
    media_site,
)
from .media_sites import (
    IMAGE_SUFFIXES as _IMAGE_SUFFIXES,
)
from .media_sites import (
    VIDEO_SUFFIXES as _VIDEO_SUFFIXES,
)
from .media_sites import (
    is_downloadable_media_page as is_downloadable_media_page,
)
from .media_sites import (
    page_hosts as _page_allowed_hosts,
)
from .media_sources import (
    RESOLVED_SITES,
    UnsupportedShortLink,
    expand_short_link,
    media_suffix,
    resolve_media,
)
from .network import (
    read_bounded_response,
    validate_connected_peer,
    validate_public_url,
)
from .paths import DOWNLOADS_ROOT, FILES_ROOT
from .regexes import (
    FACEBOOK_RE,
    INSTAGRAM_RE,
    KLIPY_RE,
    LIVE_STREAM_RE,
    REDDIT_RE,
    TIKTOK_RE,
    TUMBLR_RE,
    TWITCH_RE,
    TWITTER_RE,
    YOUTUBE_RE,
    YT_CLIP_RE,
    YT_SHORT_RE,
)
from .temp_media import TemporaryMediaError, upload_temporary_media
from .vars import base_header

if TYPE_CHECKING:
    from core import Context

DOWNLOAD_TIMEOUT: float = 10 * 60.0  # ten minutes
DOWNLOAD_TIMEOUT_MINUTES = int(DOWNLOAD_TIMEOUT // 60)
_MAX_SOURCE_BYTES = 500 * 1024 * 1024
_DIRECT_MEDIA_HEADERS = {
    **base_header,
    "Accept": "image/avif,image/webp,image/apng,image/*,video/*;q=0.8,*/*;q=0.5",
}
_MAX_PAGE_BYTES = 2 * 1024 * 1024
_MAX_EXTRACTED_MEDIA = 20

# TikTok occasionally changes which mobile app profile its API accepts.  Keep
# a small, known-good fallback list so a transient extractor response does not
# turn into a generic download failure for users.
_TIKTOK_EXTRACTOR_PROFILES: tuple[str, ...] = (
    (
        "tiktok:app_name=musical_ly;app_version=35.1.3;"
        "manifest_app_version=2023501030;aid=1233"
    ),
    (
        "tiktok:app_name=trill;app_version=35.1.3;"
        "manifest_app_version=2023501030;aid=1180"
    ),
)

# YouTube's default client set can intermittently return SABR-only formats
# and the misleading "page needs to be reloaded" error.  Try the embedded
# client first, then clients that can expose HLS or progressive fallbacks.
_YOUTUBE_AUTHENTICATED_CLIENT = "youtube:player_client=web_embedded,web_safari,mweb"

_COOKIE_MAP: list[tuple[Any, str]] = [
    (YOUTUBE_RE, str(FILES_ROOT / "cookies" / "youtube-cookies.txt")),
    (YT_SHORT_RE, str(FILES_ROOT / "cookies" / "youtube-cookies.txt")),
    (YT_CLIP_RE, str(FILES_ROOT / "cookies" / "youtube-cookies.txt")),
    (TWITTER_RE, str(FILES_ROOT / "cookies" / "twitter-cookies.txt")),
    (INSTAGRAM_RE, str(FILES_ROOT / "cookies" / "instagram-cookies.txt")),
]

# Some clients use these mirrors to share Instagram and TikTok links.  They
# expose the same post paths, so canonicalize them before regex matching,
# host allow-list validation, yt-dlp invocation, and download statistics.
_DOWNLOAD_HOST_ALIASES: dict[str, str] = {
    "kkinstagram.com": "instagram.com",
    "www.kkinstagram.com": "www.instagram.com",
    "kktiktok.com": "tiktok.com",
    "www.kktiktok.com": "www.tiktok.com",
    "www.streamable.com": "streamable.com",
    "www.coub.com": "coub.com",
    "www.imgur.com": "imgur.com",
    "www.gyazo.com": "gyazo.com",
    "m.bilibili.com": "www.bilibili.com",
    "sp.nicovideo.jp": "www.nicovideo.jp",
    "www.soundcloud.com": "soundcloud.com",
    "m.soundcloud.com": "soundcloud.com",
}


def normalize_download_url(url: str) -> str:
    """Canonicalize supported mirrors, Twitch mobile clips and Instagram reels."""
    if not isinstance(url, str):
        return url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return url
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if parsed.netloc.lower() != hostname:
        return url
    replacement = _DOWNLOAD_HOST_ALIASES.get(hostname)
    if hostname == "i.imgur.com" and parsed.path.lower().endswith(".gifv"):
        return parsed._replace(path=parsed.path[:-5] + ".mp4").geturl()
    if hostname == "m.twitch.tv" and TWITCH_RE.match(url):
        return parsed._replace(netloc="www.twitch.tv").geturl()
    if (replacement or hostname) in {"instagram.com", "www.instagram.com"}:
        reel = re.fullmatch(r"/reels?/([a-zA-Z0-9_-]{5,})/?", parsed.path)
        if reel and parsed.netloc.lower() == hostname:
            return parsed._replace(
                netloc="www.instagram.com", path=f"/reel/{reel[1]}/"
            ).geturl()
    if replacement is None:
        return url
    return parsed._replace(netloc=replacement).geturl()


def _download_key(url: str) -> str:
    """Ignore common share tags but keep signed URLs and media selectors distinct."""
    parsed = urlsplit(url)
    if parsed.hostname == "www.instagram.com" and parsed.path.startswith("/reel/"):
        query = "&".join(
            part
            for part in parsed.query.split("&")
            if part.partition("=")[0] not in {"igsh", "igshid"}
        )
        return parsed._replace(query=query).geturl()
    if parsed.scheme == "https" and parsed.netloc in {
        "youtu.be",
        "youtube.com",
        "www.youtube.com",
        "m.youtube.com",
    }:
        query = [
            part
            for part in parsed.query.split("&")
            if part and not part.startswith("si=")
        ]
        if parsed.netloc == "youtu.be" and re.fullmatch(r"/[\w-]{11}", parsed.path):
            query.insert(0, "v=" + parsed.path[1:])
            parsed = parsed._replace(netloc="www.youtube.com", path="/watch")
        return parsed._replace(query="&".join(query)).geturl()
    return url


def _get_cookies(url: str) -> Optional[str]:
    url = normalize_download_url(url)
    if media_site(url) not in {"instagram", "youtube", "twitter"}:
        return None
    for pattern, path in _COOKIE_MAP:
        if pattern.match(url) and os.path.isfile(path):
            return path
    return None


def is_discord_media_url(url: str) -> bool:
    """Return whether *url* points to a Discord-hosted attachment."""
    try:
        hostname = (urlsplit(url).hostname or "").lower().rstrip(".")
    except ValueError:
        return False
    return hostname in DISCORD_MEDIA_HOSTS


def normalize_download_site(url: str) -> str | None:
    """Never use arbitrary user-supplied hostnames as statistics labels."""
    return media_site(normalize_download_url(url))


async def record_download(
    ctx: "Context", url: str, *, auto_download: bool = False
) -> None:
    """Record one successful download while respecting the user's opt-out."""
    guild = getattr(ctx, "guild", None)
    if guild is not None and not ctx.bot.db_cache.guild_tracking_enabled(guild.id, "downloads"):
        return
    site = normalize_download_site(url)
    if site is None or ctx.bot.db_cache.user_tracking_opted_out(
        ctx.author.id, "downloads"
    ):
        return

    try:
        await ctx.bot.pool.execute(
            """
            INSERT INTO download_stats (user_id, site, auto_download, downloads)
            VALUES ($1, $2, $3, 1)
            ON CONFLICT (user_id, site, auto_download) DO UPDATE
            SET downloads = download_stats.downloads + 1,
                last_downloaded_at = now()
            """,
            ctx.author.id,
            site,
            auto_download,
        )
        if guild is not None:
            channel = getattr(ctx, "channel", None)
            await ctx.bot.pool.execute(
                """
                INSERT INTO download_events (
                    user_id, guild_id, channel_id, site, auto_download
                )
                VALUES ($1, $2, $3, $4, $5)
                """,
                ctx.author.id,
                guild.id,
                getattr(channel, "id", None),
                site,
                auto_download,
            )
    except Exception:
        ctx.bot.logger.exception("Failed to record download site statistics")


def download_format_selector(
    url: str,
    output_format: str,
    *,
    res_target: int,
) -> str:
    """Choose a yt-dlp format without rejecting X GIFs with unknown dimensions."""
    url = normalize_download_url(url)
    if is_audio_source(url) or output_format == "mp3":
        return "bestaudio/best"
    if INSTAGRAM_RE.search(url):
        return "bestvideo+bestaudio/best"

    selector = (
        f"bestvideo[height<={res_target}]+bestaudio/" f"best[height<={res_target}]"
    )
    if (
        TWITTER_RE.search(url)
        or TIKTOK_RE.search(url)
        or REDDIT_RE.search(url)
        or FACEBOOK_RE.search(url)
        or TUMBLR_RE.search(url)
    ):
        # X and TikTok sometimes expose a single progressive format whose
        # height is unknown to yt-dlp, or only expose a height above our
        # preferred target. Without this fallback the height filter removes
        # the post's only downloadable format.
        selector += "/best"
    elif media_site(url) not in {"youtube", "twitch"}:
        # Some extractors (Coub, Archive) report separate tracks without dimensions.
        selector += f"/bestvideo[height<=?{res_target}]+bestaudio/best[height<=?{res_target}]/best/bestaudio/bestvideo"
    return selector


def _summarize_yt_dlp_error(stderr: str) -> str:
    """Return a short, URL-redacted diagnostic suitable for the bot log."""
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    if not lines:
        return "no stderr output"
    detail = " | ".join(lines[-3:])
    detail = re.sub(r"https?://\S+", "<url>", detail)
    return detail[:1000]


def _instagram_failure(stderr: str, *, signed_in: bool) -> str:
    """Stop on an explicit age limit; classify other failures for retries."""
    detail = stderr.casefold()
    if age := re.search(r"\binstagram minimum age: ([1-9][0-9]?)\b", detail):
        raise DownloadError(
            f"Instagram limits this post to viewers aged **{age[1]} or older**."
        )
    if signed_in and any(
        marker in detail
        for marker in (
            "instagram media request redirected to login",
            "instagram account cookies are no longer valid",
            "login_required",
            "checkpoint_required",
            "challenge_required",
        )
    ):
        return "session"
    if re.search(
        r"http error 429|too many requests|exceeded the rate[- ]limit|please wait a few minutes",
        detail,
    ):
        return "rate-limit"
    if "no video" in detail or "requested format is not available" in detail:
        return "no-video"
    if "only available for registered users who follow" in detail:
        return "followers-only"
    if "empty media response" in detail or "http error 404" in detail:
        return "unavailable"
    return "unknown"


def _instagram_error_message(failures: set[str]) -> str:
    if "session" in failures:
        return (
            "Instagram rejected Fishie's saved session. I couldn't retrieve "
            "this post without logging in either."
        )
    if "rate-limit" in failures:
        return "Instagram is limiting requests right now. Please try again later."
    if "followers-only" in failures:
        return "Instagram says only followers of that account can see this post."
    if "no-video" in failures:
        return "I found the Instagram post but couldn't download its images."
    if "unavailable" in failures:
        return (
            "Instagram didn't return any media for this post. "
            "It may be private, restricted, or removed."
        )
    return "I couldn't download this Instagram post. Please try again later."


def _youtube_unavailable_message(stderr: str) -> str | None:
    """Return a useful message for YouTube videos blocked by a rights claim.

    yt-dlp reports a copyright block on stderr, but the downloader used to
    discard that detail and return the same generic error used for transient
    extractor failures.  A rights claim is not recoverable by retrying or by
    changing the requested format, so tell the user why this particular URL
    cannot be downloaded.
    """
    if re.search(r"blocked due to (?:the )?claimed content", stderr, re.I):
        return (
            "YouTube blocked this video because of a copyright claim, so it "
            "is not available for download."
        )
    return None


def _is_video_file(path: str) -> bool:
    return os.path.splitext(path)[1].casefold() in _VIDEO_SUFFIXES


def _needs_discord_mp4(path: str) -> bool:
    """Return whether a downloaded video needs container normalization."""
    return _is_video_file(path) and os.path.splitext(path)[1].casefold() != ".mp4"


@to_thread
def _has_faststart_header(path: str) -> bool:
    """Recognize the standard ftyp → moov layout; remux uncertain layouts."""
    with open(path, "rb") as source:
        header = source.read(256)
    if header[4:8] != b"ftyp":
        return False
    offset = int.from_bytes(header[:4], "big")
    return offset >= 8 and header[offset + 4 : offset + 8] == b"moov"


def _is_gallery_file(path: str) -> bool:
    extension = os.path.splitext(path)[1].casefold()
    # Keep formats that Discord reliably renders in a media gallery.  Other
    # video containers are still valid downloads, but should be sent as a
    # normal attachment or URL instead of being placed in an embed-like
    # gallery component.
    return extension in _IMAGE_SUFFIXES or extension in {".gif", ".mp4"}


def _normalise_extracted_url(value: object, base_url: str) -> str | None:
    if not isinstance(value, str):
        return None
    value = html_lib.unescape(value).replace("\\/", "/").strip()
    if not value or value.startswith(("data:", "blob:")):
        return None
    candidate = urljoin(base_url, value)
    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        return None
    return candidate


def _extract_html_media_urls(
    text: str,
    base_url: str,
    *,
    include_images_with_video: bool = False,
) -> list[str]:
    """Extract post media from OpenGraph, video tags, and JSON fragments."""
    soup = BeautifulSoup(text, "html.parser")
    videos: list[str] = []
    images: list[str] = []

    def add(target: list[str], value: object) -> None:
        candidate = _normalise_extracted_url(value, base_url)
        if candidate and candidate not in target:
            target.append(candidate)

    for tag in soup.find_all(("video", "source")):
        add(videos, tag.get("src"))
        add(videos, tag.get("data-src"))

    video_meta = {
        "og:video",
        "og:video:url",
        "og:video:secure_url",
        "twitter:player:stream",
    }
    image_meta = {"og:image", "og:image:url", "twitter:image", "twitter:image:src"}
    for meta in soup.find_all("meta"):
        key = str(meta.get("property") or meta.get("name") or "").lower()
        content = meta.get("content")
        if key in video_meta:
            add(videos, content)
        elif key in image_meta:
            add(images, content)

    if not videos and not images:
        for link in soup.find_all("link"):
            rel = {str(item).lower() for item in (link.get("rel") or [])}
            if "image_src" in rel:
                add(images, link.get("href"))
        for tag in soup.find_all("img"):
            add(images, tag.get("src"))
            add(images, tag.get("data-src"))

    # Some server-rendered pages only expose the CDN URL inside escaped JSON.
    # Decode the JSON-style escaped slashes before scanning.  Otherwise a URL
    # such as ``https:\/\/cdn.example/video.mp4`` is invisible to the regex.
    # Only use this fallback when the page has no media tags.  A page with an
    # OpenGraph thumbnail can also contain dozens of unrelated loading images.
    if not videos and not images:
        searchable_text = html_lib.unescape(text).replace("\\/", "/")
        escaped_urls = re.findall(
            r"https?://[^\"'<>\\\s]+?\.(?:mp4|webm|mov|gif|jpe?g|png|webp)(?:\?[^\"'<>\\\s]*)?",
            searchable_text,
            re.IGNORECASE,
        )
        for value in escaped_urls:
            add(
                videos if re.search(r"\.(?:mp4|webm|mov)$", value, re.I) else images,
                value,
            )

    extracted = videos + images if include_images_with_video else (videos or images)
    return extracted[:_MAX_EXTRACTED_MEDIA]


def _is_threads_media_url(value: str) -> bool:
    """Only accept media hosted on Meta's public CDN domains."""
    hostname = (urlsplit(value).hostname or "").lower().rstrip(".")
    return hostname.endswith(".cdninstagram.com") or hostname.endswith(".fbcdn.net")


def _extract_threads_json_media_urls(text: str, base_url: str) -> list[str]:
    """Extract each attachment from Threads' embedded post payload.

    Threads' server-rendered page stores carousel attachments in JSON script
    tags.  The normal OpenGraph tags only expose a thumbnail, while scanning
    every URL in the page also picks up profile pictures and related posts.
    Walking the first carousel payload lets us select one best URL per
    attachment without downloading unrelated assets.
    """
    soup = BeautifulSoup(text, "html.parser")

    def first_candidate(item: object) -> str | None:
        if not isinstance(item, dict):
            return None
        versions = item.get("video_versions")
        if isinstance(versions, list):
            for version in versions:
                if not isinstance(version, dict):
                    continue
                candidate = _normalise_extracted_url(version.get("url"), base_url)
                if candidate and _is_threads_media_url(candidate):
                    return candidate
        image_data = item.get("image_versions2")
        candidates = (
            image_data.get("candidates") if isinstance(image_data, dict) else None
        )
        if isinstance(candidates, list):
            for version in candidates:
                if not isinstance(version, dict):
                    continue
                candidate = _normalise_extracted_url(version.get("url"), base_url)
                if candidate and _is_threads_media_url(candidate):
                    return candidate
        return None

    def walk(value: object, depth: int = 0) -> list[str]:
        if depth > 16:
            return []
        if isinstance(value, dict):
            carousel = value.get("carousel_media")
            if isinstance(carousel, list):
                media = [
                    candidate
                    for item in carousel
                    if (candidate := first_candidate(item))
                ]
                if media:
                    return list(dict.fromkeys(media))[:_MAX_EXTRACTED_MEDIA]
            candidate = first_candidate(value)
            if candidate:
                return [candidate]
            for child in value.values():
                media = walk(child, depth + 1)
                if media:
                    return media
        elif isinstance(value, list):
            for child in value:
                media = walk(child, depth + 1)
                if media:
                    return media
        return []

    for script in soup.find_all("script", type="application/json"):
        payload = script.string or script.get_text()
        if not payload:
            continue
        try:
            value = json.loads(payload)
        except (TypeError, ValueError):
            continue
        media = walk(value)
        if media:
            return media
    return []


# ffmpeg filter for optimized GIF conversion:
#   10 fps, 480px wide (AR preserved), lanczos scaling,
#   palettegen with diff mode + 128 colors,
#   paletteuse with Bayer ordered dithering (smaller output than Floyd-Steinberg).
GIF_FILTER: str = (
    "fps=10,scale=480:-1:flags=lanczos,"
    "split[s0][s1];"
    "[s0]palettegen=max_colors=128:stats_mode=diff[p];"
    "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
)


class _DownloadJob:
    """Source and rendered files live until the last consumer has its own copy."""

    def __init__(self, source: asyncio.Task[list[str]], directory: str) -> None:
        self.source = source
        self.directory = directory
        self.outputs: dict[tuple[str, bool, MediaEdit], asyncio.Task[list[str]]] = {}
        self.users = 0

    async def close(self) -> None:
        tasks = [self.source, *self.outputs.values()]
        for task in tasks:
            if not task.done():
                task.cancel()
        try:
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            shutil.rmtree(self.directory, ignore_errors=True)


class DownloadPool:
    """Share in-flight work within one bot, never completed downloads or replies."""

    def __init__(self) -> None:
        self._jobs: dict[tuple[str, int | None, str], _DownloadJob] = {}
        # Media effects may already hold a media_semaphore slot while they
        # wait for a download. Don't acquire that semaphore recursively.
        self._slots = asyncio.Semaphore(3)

    @property
    def active_jobs(self) -> int:
        """One source job can serve several independent download requests."""
        return len(self._jobs)

    def _start(
        self, worker: Downloader, work: Callable[[], Awaitable[list[str]]]
    ) -> asyncio.Task[list[str]]:
        # A shared job may outlive the caller that started it. Keep that
        # revision even if the caller cancels while another user is waiting.
        captured = worker.ctx.bot.reload_manager.router.capture()

        async def run() -> list[str]:
            with captured():
                async with self._slots:
                    return await work()

        return asyncio.create_task(run())

    @asynccontextmanager
    async def files(self, request: Downloader) -> AsyncIterator[list[str]]:
        # Direct HTTP downloads enforce a byte limit while streaming, so
        # requests with different limits must not inherit each other's policy.
        limit = (
            request.max_filesize
            if request._uses_direct_download() and not request.ignore_checks
            else None
        )
        # A clip can fit the upload limit even if the original does not.
        # Keep a bounded processing budget, only for single direct files.
        if limit is not None:
            if request.allow_temporary_hosting:
                limit = _MAX_SOURCE_BYTES
            elif request.edit != MediaEdit():
                limit = max(limit, 50 * 1024**2)
        url = _download_key(request.url)
        key = (url, limit, "mp4")
        # A standalone YouTube audio request can fetch a much smaller stream.
        # Prefer an existing video when available, never download it again for MP3.
        if (
            request.format == "mp3"
            and urlsplit(url).hostname
            in {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}
            and (key not in self._jobs or (url, limit, "mp3") in self._jobs)
        ):
            key = (url, limit, "mp3")
        job = self._jobs.get(key)
        if job is None:
            directory = tempfile.mkdtemp(prefix=".job-", dir=DOWNLOADS_ROOT)
            worker = request._worker(directory, key[2])
            if limit is not None:
                worker.max_filesize = limit
            job = _DownloadJob(self._start(worker, worker._fetch_source), directory)
            self._jobs[key] = job

        # No await between lookup and registration. Each caller has its own
        # deadline, and only the last one leaving can cancel shared processes.
        job.users += 1
        try:
            source = await asyncio.shield(job.source)
            reduce_size = (
                request.format == "mp4"
                and request.edit == MediaEdit()
                and not request.ignore_checks
                and any(
                    _is_video_file(path)
                    and os.path.getsize(path) > request.max_filesize
                    for path in source
                )
            )
            variant = (request.format, reduce_size, request.edit)
            task = job.outputs.get(variant)
            if task is None:
                output_dir = tempfile.mkdtemp(dir=job.directory)
                worker = request._worker(output_dir, request.format)
                # Converters replace or unlink inputs. Give each format its
                # own directory entries without copying the media into memory.
                task = self._start(
                    worker,
                    lambda: worker._render_files(
                        worker._link_files(source), reduce_size=reduce_size
                    ),
                )
                job.outputs[variant] = task
            yield await asyncio.shield(task)
        finally:
            job.users -= 1
            if not job.users:
                del self._jobs[key]
                await job.close()


class Downloader:
    def __init__(
        self,
        ctx: Context,
        url: str,
        format: str = "mp4",
        filename: Optional[str] = None,
        hidden: bool = False,
        auto_download: bool = False,
        allow_temporary_hosting: bool = False,
        ignore_checks: bool = False,
        edit: MediaEdit = MediaEdit(),
    ) -> None:
        self.ctx = ctx
        self.edit = edit
        self.url = normalize_download_url(url)
        self.format = "mp3" if is_audio_source(self.url) else format
        self.auto_download = auto_download
        self.allow_temporary_hosting = allow_temporary_hosting
        self.ignore_checks = ignore_checks
        raw_filename = filename or secrets.token_urlsafe(8).strip("-")
        # Titles are user-controlled (``download --title``).  Restrict the
        # name to a plain filename so it cannot escape the download directory
        # or inject shell syntax into cleanup/logging paths.
        safe_filename = re.sub(r"[^A-Za-z0-9._-]+", "_", str(raw_filename))
        self.filename = safe_filename.strip("._")[:80] or secrets.token_urlsafe(
            8
        ).strip("-")
        self.hidden = hidden
        self.max_filesize = upload_limit(ctx)
        self._deadline: float | None = None
        self._job_dir: str | None = None
        self._cookie_file: str | None = None

    def _worker(self, directory: str, output_format: str) -> Downloader:
        worker = Downloader(
            self.ctx,
            self.url,
            format=output_format,
            filename="media",
            ignore_checks=self.ignore_checks,
        )
        worker.max_filesize = self.max_filesize
        worker.edit = self.edit
        worker._job_dir = directory
        worker._deadline = asyncio.get_running_loop().time() + DOWNLOAD_TIMEOUT
        return worker

    def _uses_direct_download(self) -> bool:
        return is_direct_media(self.url) or media_site(self.url) in RESOLVED_SITES

    def _link_files(self, source: list[str]) -> list[str]:
        if self._job_dir is None:
            raise DownloadError("The download job was not initialized.")
        paths = []
        for index, original in enumerate(source, 1):
            suffix = os.path.splitext(original)[1]
            path = os.path.join(self._job_dir, f"{self.filename}.{index:03d}{suffix}")
            os.link(original, path)
            paths.append(path)
        return paths

    @property
    def upload_limit_description(self) -> str:
        size_mb = self.max_filesize / (1024 * 1024)
        scope = "this server's" if self.ctx.guild is not None else "Discord's"
        return f"{scope} {size_mb:g} MB upload limit"

    def _remaining_timeout(self) -> float:
        if self._deadline is None:
            return DOWNLOAD_TIMEOUT
        remaining = self._deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise DownloadError(
                f"This download took longer than {DOWNLOAD_TIMEOUT_MINUTES} minutes "
                "and was stopped. "
                "Try a shorter video."
            )
        return remaining

    async def _communicate_with_timeout(
        self, proc: Any, timeout: float | None = None
    ) -> tuple[bytes, bytes]:
        """Collect subprocess output while ensuring child processes cannot linger."""
        if timeout is None:
            try:
                timeout = self._remaining_timeout()
            except DownloadError:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await proc.communicate()
                raise
        communicate_task = asyncio.create_task(proc.communicate())
        try:
            return await asyncio.wait_for(
                asyncio.shield(communicate_task), timeout=timeout
            )
        except asyncio.TimeoutError as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await communicate_task
            raise DownloadError(
                f"This download took longer than {DOWNLOAD_TIMEOUT_MINUTES} minutes "
                "and was stopped. "
                "Try a shorter video."
            ) from exc
        except asyncio.CancelledError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await communicate_task
            raise

    def _output_glob(self) -> str:
        if self._job_dir is None:
            raise DownloadError("The download job was not initialized.")
        return os.path.join(self._job_dir, f"{self.filename}.*")

    @staticmethod
    def _sort_output_paths(matches: list[str]) -> list[str]:
        def sort_key(path: str) -> tuple[int, str]:
            # Playlist entries use ``.001.``, ``.002.``, and so on. A single
            # item may use yt-dlp's ``NA`` placeholder.
            match = re.search(r"\.(\d+)\.[^.]+$", path)
            return (int(match.group(1)), path) if match else (10**9, path)

        return sorted(matches, key=sort_key)

    @staticmethod
    def _output_entry_key(path: str) -> str:
        match = re.search(r"\.(\d+|NA)\.[^.]+$", path)
        return match.group(1) if match else path

    def _find_outputs(self, pattern: str | None = None) -> list[str]:
        matches = [
            path
            for path in glob.glob(pattern or self._output_glob())
            if os.path.isfile(path)
            and os.path.splitext(path)[1].lower() in MEDIA_SUFFIXES
        ]
        if not matches:
            raise DownloadError("Download completed but no output file was found.")
        return self._sort_output_paths(matches)

    def _find_output(self) -> str:
        """Return the first output for callers that only need one item."""
        return self._find_outputs()[0]

    def _cleanup_output(self) -> None:
        for path in glob.glob(self._output_glob()):
            try:
                os.remove(path)
            except OSError:
                pass

    def _prepare_cookie_file(self, source: str) -> str:
        """Copy read-only site cookies into this download's private job directory."""
        if self._cookie_file is not None and os.path.isfile(self._cookie_file):
            return self._cookie_file
        if self._job_dir is None:
            raise DownloadError("The download job was not initialized.")

        cookie_file = os.path.join(self._job_dir, ".yt-dlp-cookies.txt")
        try:
            shutil.copyfile(source, cookie_file)
            os.chmod(cookie_file, 0o600)
        except OSError as exc:
            raise DownloadError(
                "Could not prepare site cookies for this download."
            ) from exc

        self._cookie_file = cookie_file
        return cookie_file

    async def _yt_dlp_download(self, video: str, *, res_target: int) -> list[str]:
        """Download every media entry returned by yt-dlp for a post."""

        site = media_site(video)
        is_youtube = site == "youtube"
        is_audio = is_audio_source(video) or self.format == "mp3"
        is_klipy = bool(KLIPY_RE.search(video))
        is_instagram = site == "instagram"
        is_tiktok = site == "tiktok"
        is_multi_post = site in {"instagram", "twitter", "reddit", "tumblr", "bluesky", "imgur", "weibo", "xiaohongshu"}
        is_instagram_post = is_instagram and "/p/" in urlsplit(video).path

        format_selector = download_format_selector(
            video,
            self.format,
            res_target=res_target,
        )

        args = [
            sys.executable,
            "-m",
            "utils.ytdlp_safe",
            "-f",
            format_selector,
            "-o",
            os.path.join(
                self._job_dir or "",
                f"{self.filename}.%(playlist_index)03d.%(ext)s",
            ),
            "--yes-playlist" if is_multi_post else "--no-playlist",
            "--playlist-end",
            str(_MAX_EXTRACTED_MEDIA if is_multi_post else 1),
            "--max-filesize",
            str(_MAX_SOURCE_BYTES),
            "--js-runtimes",
            "deno",
            "--retries",
            "2",
            "--fragment-retries",
            "2",
            "--print",
            "after_move:filepath",
        ]

        tiktok_extractor_arg_index: int | None = None
        if not is_audio:
            args += [
                "--merge-output-format",
                self.format if self.format in {"mkv", "webm"} else "mp4",
            ]
        cookie_arg_index: int | None = None

        if cookies := _get_cookies(video):
            cookie_arg_index = len(args)
            args += ["--cookies", self._prepare_cookie_file(cookies)]

        if is_youtube:
            args += ["--extractor-args", _YOUTUBE_AUTHENTICATED_CLIENT]
            provider_url = os.environ.get("FISHIE_YOUTUBE_POT_PROVIDER_URL", "").strip()
            if provider_url:
                args += [
                    "--extractor-args",
                    f"youtubepot-bgutilhttp:base_url={provider_url.rstrip('/')}",
                ]

        # Instagram returns different DASH manifests over this host's IPv6
        # route for some Reels.  The IPv4 response includes the matching audio
        # adaptation set that Discord needs for proper playback.
        if is_instagram:
            args.append("--force-ipv4")
            if not is_audio:
                args += ["--format-sort", f"res:{res_target}"]

        if is_tiktok:
            # TikTok's web endpoint intermittently serves an empty challenge
            # page. The mobile extractor is more reliable when it receives a
            # current, explicit app profile instead of choosing one at random.
            tiktok_extractor_arg_index = len(args) + 1
            args += [
                "--extractor-args",
                _TIKTOK_EXTRACTOR_PROFILES[0],
                "--force-ipv4",
            ]

        if not is_youtube:
            args += [
                "--add-header",
                "User-Agent:Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "--add-header",
                "Accept:text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "--add-header",
                "Accept-Language:en-US,en;q=0.9",
            ]

        if is_klipy:
            # Klipy's page extractor can be challenged by Cloudflare. yt-dlp
            # uses curl_cffi to impersonate a browser for the generic fallback.
            args += ["--extractor-args", "generic:impersonate"]

        if is_audio:
            args += ["--extract-audio", "--audio-format", "mp3"]
            self.format = "mp3"

        # Reject live broadcasts before yt-dlp starts consuming an endless
        # stream. This also catches YouTube watch URLs that resolve to live
        # content while leaving regular recorded videos available.
        args += ["--break-match-filters", "!is_live"]

        args.append(video)

        # Instagram can reject an otherwise valid public post with HTTP 400
        # when the stored session cookie is stale or incompatible with the
        # current web API. Retry once without that cookie so public posts can
        # use yt-dlp's logged-out extractor. Private/login-only posts still
        # fail normally after the anonymous attempt.
        attempts = len(_TIKTOK_EXTRACTOR_PROFILES) if is_tiktok else 1
        if is_instagram and cookie_arg_index is not None:
            attempts = 2
        last_returncode: int | None = None
        last_stderr = ""
        last_failure = ""
        downloaded_paths: list[str] = []
        instagram_failures: set[str] = set()

        for attempt in range(attempts):
            if attempt:
                self._cleanup_output()
                if is_instagram and cookie_arg_index is not None:
                    del args[cookie_arg_index : cookie_arg_index + 2]
                    cookie_arg_index = None
                    self.ctx.bot.logger.info(
                        "Retrying Instagram download without stored cookies host=%s",
                        urlsplit(video).hostname,
                    )
                elif tiktok_extractor_arg_index is not None:
                    args[tiktok_extractor_arg_index] = _TIKTOK_EXTRACTOR_PROFILES[
                        attempt
                    ]
                # Give TikTok's edge endpoint a short opportunity to recover,
                # without extending the downloader's single global deadline.
                await asyncio.sleep(min(0.75, self._remaining_timeout()))

            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                stdout, stderr_raw = await self._communicate_with_timeout(proc)
            except DownloadError:
                self._cleanup_output()
                raise

            last_returncode = proc.returncode
            last_stderr = stderr_raw.decode(errors="replace").strip()

            try:
                output_paths = self._find_outputs()
            except DownloadError:
                output_paths = []
            downloaded_paths = output_paths
            if is_instagram and (proc.returncode != 0 or not output_paths):
                # A failed worker may also leave .part and .ytdl files.
                downloaded_paths = [
                    path
                    for path in output_paths
                    if _is_video_file(path) or path.endswith(".mp3")
                ]
                reason = _instagram_failure(
                    last_stderr, signed_in=cookie_arg_index is not None
                )
                instagram_failures.add(reason)
                # A photo is a successful lookup. Keep the current session
                # for its image and preserve any videos from the same carousel.
                if reason in {"no-video", "rate-limit"}:
                    break

            if proc.returncode != 0:
                if "is_live" in last_stderr and "filter" in last_stderr:
                    self._cleanup_output()
                    raise DownloadError(
                        "Live streams cannot be downloaded. Please provide a recorded video."
                    )
                last_failure = "yt-dlp exited before producing a media file."
                if attempt + 1 < attempts:
                    self.ctx.bot.logger.warning(
                        "yt-dlp attempt failed host=%s attempt=%s/%s; retrying",
                        urlsplit(video).hostname,
                        attempt + 1,
                        attempts,
                    )
                    continue
            else:
                if output_paths:
                    if not is_instagram_post:
                        return output_paths
                    break
                last_failure = "yt-dlp completed without producing a media file."
                if attempt + 1 < attempts:
                    self.ctx.bot.logger.warning(
                        "yt-dlp produced no output host=%s attempt=%s/%s; retrying",
                        urlsplit(video).hostname,
                        attempt + 1,
                        attempts,
                    )
                    continue

            break

        # Instagram carousels can mix videos and images. The normal format
        # download produces the video entries, while this thumbnail pass fills
        # in any image entries whose extractor reports no video formats.
        if "no-video" in instagram_failures or (
            is_instagram_post
            and (downloaded_paths or "unknown" in instagram_failures)
            and "rate-limit" not in instagram_failures
        ):
            thumbnail_paths = await self._instagram_thumbnail_download(
                video, instagram_failures
            )
            if thumbnail_paths:
                outputs_by_entry = {
                    self._output_entry_key(path): path for path in downloaded_paths
                }
                for path in thumbnail_paths:
                    outputs_by_entry.setdefault(self._output_entry_key(path), path)
                downloaded_paths = self._sort_output_paths(
                    list(outputs_by_entry.values())
                )
        if is_instagram:
            if downloaded_paths:
                return downloaded_paths
            self.ctx.bot.logger.warning(
                "Instagram download failed host=%s reasons=%s",
                urlsplit(video).hostname,
                ",".join(sorted(instagram_failures)),
            )
            raise DownloadError(_instagram_error_message(instagram_failures))

        if is_youtube and (
            blocked_message := _youtube_unavailable_message(last_stderr)
        ):
            self._cleanup_output()
            self.ctx.bot.logger.warning(
                "YouTube rejected the video because of a claimed-content block "
                "host=%s",
                urlsplit(video).hostname,
            )
            raise DownloadError(blocked_message)

        self.ctx.bot.logger.error(
            "yt-dlp failed exit=%s host=%s attempts=%s detail=%s",
            last_returncode,
            urlsplit(video).hostname,
            attempts,
            _summarize_yt_dlp_error(last_stderr),
        )
        if last_failure:
            self.ctx.bot.logger.error(last_failure)
        raise DownloadError(
            "Failed to download. The site may be blocking "
            "the request, or the video may be unavailable."
        )

    async def _instagram_thumbnail_download(
        self, video: str, failures: set[str]
    ) -> list[str] | None:
        """Download image entries without reusing a rejected session."""
        thumbnail_glob = os.path.join(
            self._job_dir or "", f"{self.filename}.thumbnail.*"
        )
        args = [
            sys.executable,
            "-m",
            "utils.ytdlp_safe",
            "--yes-playlist",
            "--force-ipv4",
            "--ignore-no-formats-error",
            "--skip-download",
            "--write-thumbnail",
            "--convert-thumbnails",
            "jpg",
            "-o",
            os.path.join(
                self._job_dir or "",
                f"{self.filename}.thumbnail.%(playlist_index)03d.%(ext)s",
            ),
        ]

        cookie_arg_index: int | None = None
        if "session" not in failures and (cookies := _get_cookies(video)):
            cookie_arg_index = len(args)
            args += ["--cookies", self._prepare_cookie_file(cookies)]

        args += [
            "--add-header",
            "User-Agent:Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 "
            "Safari/537.36",
            "--add-header",
            "Accept:text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "--add-header",
            "Accept-Language:en-US,en;q=0.9",
            video,
        ]

        attempts = 2 if cookie_arg_index is not None else 1
        for attempt in range(attempts):
            if attempt:
                for path in glob.glob(thumbnail_glob):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                if cookie_arg_index is not None:
                    del args[cookie_arg_index : cookie_arg_index + 2]
                    cookie_arg_index = None
                    self.ctx.bot.logger.info(
                        "Retrying Instagram thumbnail lookup without stored cookies "
                        "host=%s",
                        urlsplit(video).hostname,
                    )

            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
            )
            try:
                _, stderr_raw = await self._communicate_with_timeout(proc)
            except DownloadError:
                for path in glob.glob(thumbnail_glob):
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                raise

            if proc.returncode == 0:
                paths = [
                    path
                    for path in glob.glob(thumbnail_glob)
                    if os.path.isfile(path)
                    and os.path.splitext(path)[1].casefold() in _IMAGE_SUFFIXES
                ]
                if paths:
                    return self._sort_output_paths(paths)

            reason = _instagram_failure(
                stderr_raw.decode(errors="replace"),
                signed_in=cookie_arg_index is not None,
            )
            failures.add(reason)
            if reason == "rate-limit":
                break

        for path in glob.glob(thumbnail_glob):
            try:
                os.remove(path)
            except OSError:
                pass
        return None

    async def _fetch_page_html(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> str:
        """Fetch a supported public page while validating every redirect."""
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        allowed_hosts = _page_allowed_hosts(hostname)
        current = url
        request_headers = {
            **base_header,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            **(headers or {}),
        }

        try:
            async with asyncio.timeout(self._remaining_timeout()):
                for _ in range(6):
                    await validate_public_url(
                        current,
                        allowed_hosts=allowed_hosts,
                        allow_http=False,
                    )
                    async with self.ctx.session.get(
                        current,
                        headers=request_headers,
                        allow_redirects=False,
                    ) as response:
                        validate_connected_peer(response)
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise DownloadError(
                                    "The source page returned an invalid redirect."
                                )
                            current = urljoin(current, location)
                            continue
                        if response.status != 200:
                            raise DownloadError(
                                f"The source page returned HTTP {response.status}."
                            )
                        content_type = response.headers.get("Content-Type", "").lower()
                        if content_type and not content_type.startswith(
                            ("text/html", "application/xhtml+xml")
                        ):
                            raise DownloadError("The source page did not return HTML.")
                        data = await read_bounded_response(response, _MAX_PAGE_BYTES)
                        return data.decode("utf-8", errors="replace")
        except DownloadError:
            raise
        except commands.CommandError as exc:
            raise DownloadError("The source page could not be fetched.") from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise DownloadError("The source page could not be fetched.") from exc

        raise DownloadError("The source page redirected too many times.")

    @staticmethod
    def _pixiv_artwork_id(url: str) -> str | None:
        match = re.search(
            r"(?:/artworks/|illust_id=)(?P<id>\d+)",
            url,
            re.IGNORECASE,
        )
        return match.group("id") if match else None

    async def _pixiv_media_urls(self, url: str) -> list[str]:
        """Resolve every page of a public Pixiv illustration."""
        artwork_id = self._pixiv_artwork_id(url)
        if artwork_id is None:
            return []

        api_url = f"https://www.pixiv.net/ajax/illust/{artwork_id}/pages?lang=en"
        headers = {
            **base_header,
            "Accept": "application/json,text/plain,*/*",
            "Referer": f"https://www.pixiv.net/artworks/{artwork_id}",
        }
        try:
            await validate_public_url(
                api_url,
                allowed_hosts={"www.pixiv.net", "pixiv.net"},
                allow_http=False,
            )
            async with asyncio.timeout(self._remaining_timeout()):
                async with self.ctx.session.get(
                    api_url,
                    headers=headers,
                    allow_redirects=False,
                ) as response:
                    validate_connected_peer(response)
                    if response.status == 200:
                        payload = await response.json(content_type=None)
                    else:
                        payload = None
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError,
            commands.CommandError,
        ):
            payload = None

        results: list[str] = []
        body = payload.get("body") if isinstance(payload, dict) else None
        if isinstance(body, list):
            for item in body:
                original = (
                    item.get("urls", {}).get("original")
                    if isinstance(item, dict)
                    else None
                )
                parsed = urlsplit(original) if isinstance(original, str) else None
                if (
                    isinstance(original, str)
                    and parsed
                    and parsed.scheme == "https"
                    and parsed.hostname in {"i.pximg.net", "s.pximg.net"}
                    and original not in results
                ):
                    results.append(original)

        if results:
            return results[:_MAX_EXTRACTED_MEDIA]

        # Pixiv occasionally denies the AJAX request to an unauthenticated
        # client. The public page still includes an OpenGraph image in that
        # case, which at least preserves single-image downloads.
        try:
            page = await self._fetch_page_html(url)
        except DownloadError:
            return []
        return [
            candidate
            for candidate in _extract_html_media_urls(page, url)
            if (urlsplit(candidate).hostname or "").lower()
            in {"i.pximg.net", "s.pximg.net"}
        ][:_MAX_EXTRACTED_MEDIA]

    async def _threads_share_redirect_url(self, url: str) -> str:
        """Resolve a Threads ``/share/<token>`` URL to its post URL.

        Share links return the normal Threads application shell unless the
        private ``__a=1`` response is requested.  That response is still
        public and contains a short-lived, same-host redirect to the post.
        """
        parsed = urlsplit(url)
        if "/share/" not in parsed.path.lower():
            return url

        query = [(key, value) for key, value in parse_qsl(parsed.query) if key != "__a"]
        query.append(("__a", "1"))
        resolver_url = urlunsplit(
            (
                parsed.scheme,
                parsed.netloc,
                parsed.path,
                urlencode(query),
                parsed.fragment,
            )
        )
        hostname = (parsed.hostname or "").lower().rstrip(".")
        try:
            await validate_public_url(
                resolver_url,
                allowed_hosts=_page_allowed_hosts(hostname),
                allow_http=False,
            )
            async with asyncio.timeout(self._remaining_timeout()):
                async with self.ctx.session.get(
                    resolver_url,
                    headers={
                        "User-Agent": "Mozilla/5.0",
                        "Accept": "application/x-javascript,application/json;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                    allow_redirects=False,
                ) as response:
                    validate_connected_peer(response)
                    if response.status != 200:
                        return url
                    body = await read_bounded_response(response, 128 * 1024)
            raw = body.decode("utf-8", errors="replace").removeprefix("for (;;);")
            payload = json.loads(raw)
            redirect = payload.get("redirect") if isinstance(payload, dict) else None
            candidate = _normalise_extracted_url(redirect, url)
            if not candidate:
                return url
            await validate_public_url(
                candidate,
                allowed_hosts=_page_allowed_hosts(hostname),
                allow_http=False,
            )
            return candidate
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            UnicodeError,
            ValueError,
            commands.CommandError,
        ):
            return url

    async def _threads_oembed_media_urls(self, url: str | None = None) -> list[str]:
        """Use Threads' public oEmbed response when the post HTML is sparse."""
        endpoint = "https://graph.threads.net/oembed"
        target_url = url or self.url
        try:
            await validate_public_url(
                endpoint,
                allowed_hosts={"graph.threads.net"},
                allow_http=False,
            )
            async with asyncio.timeout(self._remaining_timeout()):
                async with self.ctx.session.get(
                    endpoint,
                    params={"url": target_url},
                    headers={**base_header, "Accept": "application/json"},
                    allow_redirects=False,
                ) as response:
                    validate_connected_peer(response)
                    if response.status != 200:
                        return []
                    payload = await response.json(content_type=None)
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            ValueError,
            commands.CommandError,
        ):
            return []

        if not isinstance(payload, dict):
            return []
        media: list[str] = []
        embedded_html = payload.get("html")
        if isinstance(embedded_html, str):
            media.extend(
                _extract_html_media_urls(
                    embedded_html,
                    target_url,
                    include_images_with_video=True,
                )
            )
        for key in (
            "media_url",
            "video_url",
            "image_url",
            "thumbnail_url",
        ):
            candidate = _normalise_extracted_url(payload.get(key), target_url)
            if candidate and candidate not in media:
                media.append(candidate)
        return media[:_MAX_EXTRACTED_MEDIA]

    async def _download_site_media(self, site: str) -> list[str] | None:
        """Resolve sites without a maintained yt-dlp extractor."""
        if site == "pixiv":
            media_urls = await self._pixiv_media_urls(self.url)
            referer = "https://www.pixiv.net/"
        elif site == "threads":
            resolved_url = await self._threads_share_redirect_url(self.url)
            try:
                page = await self._fetch_page_html(
                    resolved_url,
                    headers={"User-Agent": "Mozilla/5.0"},
                )
            except DownloadError:
                page = ""
            media_urls = _extract_threads_json_media_urls(page, resolved_url)
            if not media_urls:
                media_urls = _extract_html_media_urls(page, resolved_url)
            if not media_urls:
                media_urls = await self._threads_oembed_media_urls(resolved_url)
            referer = resolved_url
        else:
            media_urls = await resolve_media(self.ctx.session, site, self.url)
            if not media_urls:
                return None
            # Never forward signed share parameters to another host.
            referer = f"https://{urlsplit(self.url).hostname}/"

        if not media_urls:
            raise DownloadError("No public media was found on that page.")

        paths: list[str] = []
        budget = _MAX_SOURCE_BYTES
        urls = list(dict.fromkeys(u for u in media_urls if isinstance(u, str)))
        for index, media_url in enumerate(urls[:_MAX_EXTRACTED_MEDIA], start=1):
            if budget <= 0:
                break
            try:
                path = await self._download_direct_media(
                    media_url,
                    headers={"Referer": referer},
                    output_stem=f"{self.filename}.{index:03d}",
                    budget=budget,
                )
            except DownloadError as exc:
                if len(urls) == 1:
                    raise
                self.ctx.bot.logger.warning(
                    "Source media item failed host=%s detail=%s",
                    urlsplit(media_url).hostname,
                    str(exc),
                )
                continue
            paths.append(path)
            budget -= os.path.getsize(path)
        if not paths:
            raise DownloadError("The source media could not be downloaded.")
        return paths

    async def _download_direct_media(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        output_stem: str | None = None,
        budget: int = _MAX_SOURCE_BYTES,
    ) -> str:
        """Download a public direct image or video without invoking yt-dlp."""
        if self._job_dir is None:
            raise DownloadError("The download job was not initialized.")

        current = url
        request_headers = {**_DIRECT_MEDIA_HEADERS, **(headers or {})}
        output_path: str | None = None
        try:
            async with asyncio.timeout(self._remaining_timeout()):
                for _ in range(6):
                    await validate_public_url(current, allow_http=False)
                    async with self.ctx.session.get(
                        current,
                        headers=request_headers,
                        allow_redirects=False,
                    ) as response:
                        validate_connected_peer(
                            response,
                            allow_missing_peer=(
                                (urlsplit(current).hostname or "")
                                .casefold()
                                .rstrip(".")
                                in DIRECT_MEDIA_HOSTS
                            ),
                        )
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise DownloadError(
                                    "The media server returned an invalid redirect."
                                )
                            current = urljoin(current, location)
                            continue
                        if response.status != 200:
                            raise DownloadError(
                                f"The media server returned HTTP {response.status}."
                            )

                        content_type = (
                            response.headers.get("Content-Type", "")
                            .split(";", 1)[0]
                            .lower()
                        )
                        if content_type and not (
                            content_type.startswith(("image/", "video/", "audio/"))
                            or content_type in {
                                "application/octet-stream", "application/ogg",
                                "application/binary", "binary/octet-stream",
                            }
                        ):
                            raise DownloadError("That URL did not return a public media file.")

                        limit = budget if self.ignore_checks else min(budget, self.max_filesize)
                        if response.content_length is not None and response.content_length > limit:
                            raise DownloadError(f"This file exceeds the {limit / 1024**2:g} MB limit.")
                        try:
                            header = await response.content.readexactly(128)
                        except asyncio.IncompleteReadError as error:
                            header = error.partial
                        suffix = media_suffix(
                            header, content_type, os.path.splitext(urlsplit(current).path)[1].lower()
                        )
                        if not suffix or len(header) > limit:
                            raise DownloadError("The link didn't return a supported image, video or audio file.")
                        stem = output_stem or self.filename
                        output_path = os.path.join(self._job_dir, f"{stem}{suffix}")
                        size = len(header)
                        with open(output_path, "wb") as output:
                            output.write(header)
                            async for chunk in response.content.iter_chunked(64 * 1024):
                                size += len(chunk)
                                if size > limit:
                                    raise DownloadError(f"This file exceeds the {limit / 1024**2:g} MB limit.")
                                output.write(chunk)
                        return output_path
        except DownloadError:
            if output_path:
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            raise
        except commands.CommandError as exc:
            if output_path:
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            raise DownloadError("The requested media could not be downloaded.") from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if output_path:
                try:
                    os.remove(output_path)
                except OSError:
                    pass
            raise DownloadError("The requested media could not be downloaded.") from exc

        raise DownloadError("The media server redirected too many times.")

    async def _convert_to_gif(
        self, input_path: str, *, full_frames: bool = False
    ) -> str:
        """Convert a video file to an optimized GIF via ffmpeg.

        Returns the path to the new ``.gif`` file (the original is removed).
        """
        output_path = input_path.rsplit(".", 1)[0] + ".gif"
        args = [
            "ffmpeg",
            *FILE_INPUT,
            "-i",
            input_path,
            "-vf",
            GIF_FILTER,
        ]
        if full_frames:
            # Klipy's native GIFs sometimes use partial-frame rectangles that
            # Discord renders as corrupted blocks. Encode independent frames
            # so every client receives a complete image for each animation step.
            args += ["-gifflags", "-offsetting-transdiff"]
        args += [
            "-y",
            output_path,
        ]
        proc = await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            _, stderr_raw = await self._communicate_with_timeout(proc)
        except DownloadError:
            self._cleanup_output()
            try:
                os.remove(input_path)
            except OSError:
                pass
            raise

        if proc.returncode != 0:
            try:
                os.remove(input_path)
            except OSError:
                pass
            stderr = stderr_raw.decode(errors="replace").strip() if stderr_raw else ""
            tail = stderr.rsplit("\n", 1)[-1] if stderr else "unknown error"
            raise DownloadError(f"GIF conversion failed: {tail}")

        try:
            os.remove(input_path)
        except OSError:
            pass
        return output_path

    async def _probe_media(self, path: str) -> tuple[list[dict[str, Any]], float]:
        """Check streams and duration together, including for automatic GIFs."""
        proc = await asyncio.create_subprocess_exec(
            "ffprobe",
            *FILE_INPUT,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,pix_fmt,codec_tag_string:format=duration",
            "-of",
            "json",
            path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        stdout, _ = await self._communicate_with_timeout(proc)
        if proc.returncode:
            return [], 0.0
        try:
            metadata = json.loads(stdout)
        except ValueError:
            return [], 0.0
        try:
            duration = float(metadata.get("format", {}).get("duration", 0))
        except (TypeError, ValueError):
            duration = 0.0
        return metadata.get("streams", []), duration

    async def _mobile_mp4_streams(
        self, path: str, streams: list[dict[str, Any]]
    ) -> tuple[bool, bool, bool]:
        """Return whether video, audio and the entire file can be reused."""
        video = next((s for s in streams if s.get("codec_type") == "video"), {})
        audio = [s for s in streams if s.get("codec_type") == "audio"]
        copy_video = video.get("codec_name") == "h264" and video.get("pix_fmt") in {
            "yuv420p",
            "yuvj420p",
        }
        copy_audio = all(s.get("codec_name") == "aac" for s in audio)
        passthrough = (
            copy_video
            and copy_audio
            and len(streams) == 1 + len(audio)
            and video.get("codec_tag_string") == "avc1"
            and path.lower().endswith(".mp4")
            and await _has_faststart_header(path)
        )
        return copy_video, copy_audio, passthrough

    async def _convert_to_mobile_mp4(
        self, input_path: str, *, reduce_size: bool = False
    ) -> str:
        """Keep compatible streams, remux if necessary, encode only as a fallback."""
        streams, _ = await self._probe_media(input_path)
        copy_video, copy_audio, passthrough = await self._mobile_mp4_streams(
            input_path, streams
        )
        if passthrough and not reduce_size:
            return input_path

        output_path = input_path.rsplit(".", 1)[0] + ".compatible.mp4"
        final_path = input_path.rsplit(".", 1)[0] + ".mp4"
        scale = []
        if reduce_size:
            copy_video = False
            # Cap the shorter side in landscape and portrait without upscaling.
            scale = [
                "-vf",
                "scale='if(gt(iw,ih),-2,min(720,iw))':'if(gt(iw,ih),min(720,ih),-2)'",
            ]
        video = [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
        ]
        audio = ["-c:a", "aac", "-b:a", "192k"]
        codecs = (["-c:v", "copy"] if copy_video else video) + (
            ["-c:a", "copy"] if copy_audio else audio
        )
        # Even a nominally compatible stream can have invalid muxing metadata.
        # Fall back to the original encoder once, within the same job deadline.
        attempts = [codecs]
        if copy_video or copy_audio:
            attempts.append(video + audio)
        try:
            for attempt in attempts:
                proc = await asyncio.create_subprocess_exec(
                    "ffmpeg",
                    "-nostdin",
                    "-v",
                    "error",
                    *FILE_INPUT,
                    "-i",
                    input_path,
                    "-map",
                    "0:v:0",
                    "-map",
                    "0:a?",
                    *scale,
                    *attempt,
                    "-movflags",
                    "+faststart",
                    "-y",
                    output_path,
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    start_new_session=True,
                )
                await self._communicate_with_timeout(proc)
                if proc.returncode == 0:
                    break
            else:
                raise DownloadError("Video compatibility conversion failed.")
            os.replace(output_path, final_path)
            if input_path != final_path:
                os.remove(input_path)
        except OSError as exc:
            raise DownloadError("Video compatibility conversion failed.") from exc
        finally:
            try:
                os.remove(output_path)
            except OSError:
                pass
        return final_path

    async def _convert_video_container(self, input_path: str) -> str:
        output_path = os.path.splitext(input_path)[0] + f".{self.format}"
        codecs = (
            ["-c", "copy"]
            if self.format == "mkv"
            else ["-c:v", "libvpx-vp9", "-crf", "30", "-b:v", "0", "-c:a", "libopus"]
        )
        if self.format == "mkv" and input_path.lower().endswith(".gif"):
            codecs = [
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            ]
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-y",
            *FILE_INPUT,
            "-i",
            input_path,
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            *codecs,
            output_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        await self._communicate_with_timeout(proc)
        if proc.returncode != 0:
            raise DownloadError(
                f"Could not convert this video to {self.format.upper()}."
            )
        os.remove(input_path)
        return output_path

    async def _extract_audio(self, path: str) -> str | None:
        output = os.path.splitext(path)[0] + ".mp3"
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-y",
            *FILE_INPUT,
            "-i",
            path,
            "-map",
            "0:a:0",
            "-vn",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "4",
            output,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        _, stderr = await self._communicate_with_timeout(proc)
        if proc.returncode != 0:
            if b"matches no streams" in stderr:
                return None
            raise DownloadError("I couldn't extract the audio from this video.")
        return output

    def _attachment_filename(self, path: str, index: int, total: int) -> str:
        extension = os.path.splitext(path)[1].casefold() or ".mp4"
        if total == 1:
            return f"{self.filename}{extension}"
        return f"{self.filename}-{index}{extension}"

    async def _fetch_source(self) -> list[str]:
        site = media_site(self.url)
        if any(pattern.match(self.url) for pattern in LIVE_STREAM_RE) and site != "kick":
            raise DownloadError(
                "Live streams cannot be downloaded. Please provide a recorded video."
            )
        if not site or site == "short":
            raise DownloadError("That website is not supported.")
        try:
            await validate_public_url(self.url)
        except commands.CommandError as exc:
            raise DownloadError(str(exc)) from exc

        if is_direct_media(self.url):
            return [await self._download_direct_media(self.url)]
        if site in RESOLVED_SITES:
            paths = await self._download_site_media(site)
            if paths:
                return paths
        outputs = await self._yt_dlp_download(self.url, res_target=1080)
        if sum(os.path.getsize(path) for path in outputs) > _MAX_SOURCE_BYTES:
            raise DownloadError("The combined download exceeds the 500 MB limit.")
        return outputs

    async def _edit_download(self, path: str) -> str:
        streams, duration = await self._probe_media(path)
        audio = any(s.get("codec_type") == "audio" for s in streams)
        fmt = self.format
        if fmt == "mp4" and (
            path.lower().endswith(".gif")
            or urlsplit(self.url).hostname == "static.klipy.com"
            or (TWITTER_RE.search(self.url) and not audio)
        ):
            fmt = "gif"
        if self.edit.mute and fmt == "mp3":
            raise DownloadError("MP3 output can't be muted.")
        # A size target is a ceiling. Re-encoding a compatible file that
        # already fits can make it larger, especially on boosted servers.
        if (
            self.edit.limit is not None
            and self.edit == MediaEdit(limit=self.edit.limit)
            and path.lower().endswith(f".{fmt}")
            and os.path.getsize(path) <= self.edit.limit
        ):
            if fmt == "mp4":
                _, _, compatible = await self._mobile_mp4_streams(path, streams)
                if compatible:
                    return path
            elif (fmt == "gif" and duration <= 30) or (fmt == "mp3" and audio):
                return path
        output = f"{path}.edited.{fmt}"
        for attempt in range(2 if self.edit.limit else 1):
            try:
                args = self.edit.arguments(path, output, fmt, duration, audio, attempt)
            except ValueError as exc:
                raise DownloadError(str(exc)) from exc
            proc = await asyncio.create_subprocess_exec(
                *args,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            await self._communicate_with_timeout(proc)
            if (
                proc.returncode
                or not os.path.isfile(output)
                or not os.path.getsize(output)
            ):
                raise DownloadError(
                    "I couldn't edit that file. Check its format and timestamps."
                )
            if not self.edit.limit or os.path.getsize(output) <= self.edit.limit:
                return output
        raise DownloadError(
            "I couldn't fit that clip. Try a larger size or a shorter section."
        )

    async def _render_files(
        self, output_paths: list[str], *, reduce_size: bool
    ) -> list[str]:
        if all(os.path.splitext(path)[1].lower() in AUDIO_SUFFIXES for path in output_paths):
            self.format = "mp3"
        if self.edit != MediaEdit():
            clips = [
                path
                for path in output_paths
                if os.path.splitext(path)[1].lower() not in _IMAGE_SUFFIXES
            ]
            if not clips:
                raise DownloadError(
                    "Clipping and compression require a video, animation or audio file."
                )
            return [await self._edit_download(path) for path in clips]
        if self.format == "mp3":
            audio = []
            for path in output_paths:
                if path.lower().endswith(".mp3"):
                    audio.append(path)
                elif _is_video_file(path) or os.path.splitext(path)[1].lower() in AUDIO_SUFFIXES:
                    track = await self._extract_audio(path)
                    if track:
                        audio.append(track)
            if not audio:
                raise DownloadError("This media doesn't have an audio track.")
            return audio

        is_klipy_media = urlsplit(self.url).hostname == "static.klipy.com"

        # Instagram may return VP9 in MP4, which freezes on Discord mobile.
        # Validate those streams even when the file extension looks correct.
        if self.format == "mp4":
            for index, output_path in enumerate(output_paths):
                if _is_video_file(output_path) and (
                    reduce_size
                    or INSTAGRAM_RE.search(self.url)
                    or _needs_discord_mp4(output_path)
                ):
                    output_paths[index] = await self._convert_to_mobile_mp4(
                        output_path, reduce_size=reduce_size
                    )

        if self.format in {"mkv", "webm"}:
            for index, output_path in enumerate(output_paths):
                if (
                    _is_video_file(output_path)
                    or (self.format == "mkv" and output_path.lower().endswith(".gif"))
                ) and not output_path.lower().endswith(f".{self.format}"):
                    output_paths[index] = await self._convert_video_container(
                        output_path
                    )

        # Explicit GIFs, silent Twitter clips and Klipy animations can all
        # use the same video source, without discarding audio for MP3 callers.
        if self.format == "gif" or (
            self.format == "mp4" and (is_klipy_media or TWITTER_RE.search(self.url))
        ):
            for index, path in enumerate(output_paths):
                if not _is_video_file(path):
                    continue
                streams, duration = await self._probe_media(path)
                if (
                    self.format == "mp4"
                    and not is_klipy_media
                    and any(s.get("codec_type") == "audio" for s in streams)
                ):
                    continue
                if duration > 30:
                    raise DownloadError(
                        "GIF conversion is limited to videos 30 seconds or shorter. "
                        f"This video is {duration:.0f} seconds."
                    )
                output_paths[index] = await self._convert_to_gif(
                    path, full_frames=is_klipy_media
                )

        return output_paths

    async def _resolve_source(self) -> None:
        if media_site(self.url) == "short":
            self.url = normalize_download_url(await expand_short_link(self.ctx.session, self.url))
        if media_site(self.url) in {"tenor", "klipy"} and not is_direct_media(self.url):
            from .converters import resolve_gif_page
            try:
                self.url = await resolve_gif_page(self.ctx, self.url)
            except commands.BadArgument as error:
                raise DownloadError(str(error)) from error
        if is_audio_source(self.url):
            self.format = "mp3"

    async def _download_all(self) -> list[discord.File]:
        await self._resolve_source()
        async with self.ctx.bot.download_pool.files(self) as paths:
            if (
                not self.ignore_checks
                and not self.allow_temporary_hosting
                and any(os.path.getsize(path) > self.max_filesize for path in paths)
            ):
                raise DownloadError(
                    f"The downloaded media exceeds {self.upload_limit_description}."
                )
            # Each Discord upload owns its file handles and filenames. The
            # shared job can be removed as soon as everyone has their links.
            output_paths = self._link_files(paths)
        total = len(output_paths)
        return [
            discord.File(
                path,
                filename=self._attachment_filename(path, index, total),
            )
            for index, path in enumerate(output_paths, start=1)
        ]

    async def _prepare_file_for_temporary_hosting(
        self, file: discord.File
    ) -> discord.File:
        """Normalize a default-format video before sending it to file hosting.

        A caller-supplied format must be preserved.  When the default MP4
        download happens to produce a container Discord does not render well,
        only the copy that is about to be hosted is transcoded.  Local
        attachments therefore retain their requested format and can be sent
        normally when they fit Discord's limit.
        """
        if self.format != "mp4" or not _needs_discord_mp4(file.filename):
            return file

        source_path = getattr(file.fp, "name", None)
        if not isinstance(source_path, str) or not os.path.isfile(source_path):
            return file

        original_filename = file.filename
        file.close()
        try:
            converted_path = await self._convert_to_mobile_mp4(source_path)
        except (DownloadError, OSError) as error:
            # Hosting the original is still preferable to losing the
            # download.  It will be presented as a normal link rather than an
            # attempted media-gallery embed.
            self.ctx.bot.logger.warning(
                "Could not normalize %s for temporary hosting: %s",
                original_filename,
                error,
            )
            return discord.File(source_path, filename=original_filename)

        converted_filename = os.path.splitext(original_filename)[0] + ".mp4"
        return discord.File(converted_path, filename=converted_filename)

    async def send_tenor_gif(self, source_url: str) -> None:
        """Use normal download presentation for Tenor's direct GIF response."""
        with self.ctx.bot.operations.track("downloads"):
            started = time.monotonic()
            image = cast(BytesIO, await to_image(self.ctx.session, self.url))
            # Tenor attachments have always been private for interaction requests.
            if self.ctx.interaction is not None and image.getbuffer().nbytes <= self.max_filesize:
                self.hidden = True
            with image, closing(discord.File(image, filename="tenor.gif")) as file:
                async with self.ctx.bot.media_semaphore:
                    sent = await self._send_files([file], time.monotonic() - started)
            if sent:
                await record_download(self.ctx, source_url, auto_download=self.auto_download)

    async def _download_and_send(self) -> bool:
        started = time.monotonic()

        try:
            files = await self._download_all()
        except DownloadError as e:
            self._cleanup_output()
            if self.auto_download and isinstance(e, UnsupportedShortLink):
                return False
            await self.ctx.send(str(e), ephemeral=self.hidden)
            return False

        try:
            async with self.ctx.bot.media_semaphore:
                return await self._send_files(files, time.monotonic() - started)
        finally:
            for file in files:
                file.close()

    async def _send_files(self, files: list[discord.File], elapsed: float) -> bool:
        # Discord accepts at most ten attachments per message. Keep every
        # carousel item by sending it in ordered batches when necessary.
        batches = [files[index : index + 10] for index in range(0, len(files), 10)]
        reference = self.ctx.message.to_reference(fail_if_not_exists=False)
        for batch_index, batch in enumerate(batches):
            send = self.ctx.send_new if batch_index else self.ctx.send
            hosted: dict[int, str] = {}
            local_files: list[discord.File] = []
            try:
                for index, file in enumerate(batch):
                    if self._file_size(file) <= self.max_filesize:
                        local_files.append(file)
                        continue
                    hosted_file = await self._prepare_file_for_temporary_hosting(file)
                    if hosted_file is not file:
                        batch[index] = hosted_file
                        files[batch_index * 10 + index] = hosted_file
                        file = hosted_file
                    if self._file_size(file) <= self.max_filesize:
                        local_files.append(file)
                        continue
                    hosted[index] = await upload_temporary_media(
                        self.ctx.bot,
                        file.fp,  # type: ignore[arg-type]
                        file.filename,
                        content_type=mimetypes.guess_type(file.filename)[0],
                        ignore_size_limit=self.ignore_checks,
                    )

                items = tuple(
                    MediaItem(
                        f.filename, self._file_size(f), hosted.get(i), _is_gallery_file(f.filename)
                    )
                    for i, f in enumerate(batch)
                )
                info_text = media_footer(
                    self.ctx.author.mention, sum(item.size for item in items), elapsed
                )
                options: dict[str, Any] = {}
                if hosted or any(item.gallery for item in items):
                    post = MediaPost(
                        items, self.max_filesize, footer=info_text, plain=self.format == "mkv"
                    )
                    options = post.render(self.ctx.bot.embedcolor)
                if self.format == "mkv":
                    options["suppress_embeds"] = True
                elif not options:
                    options["content"] = info_text
                    options["allowed_mentions"] = discord.AllowedMentions.none()
                await send(
                    files=local_files,
                    reference=reference if batch_index == 0 else None,
                    ephemeral=self.hidden,
                    **options,
                )
            except TemporaryMediaError as error:
                await send(
                    "A file exceeded Discord's upload limit and could not be "
                    "hosted temporarily. Try a shorter or smaller media file.",
                    ephemeral=self.hidden,
                )
                self.ctx.bot.logger.warning("temporary media upload failed: %s", error)
                return False
            except discord.HTTPException:
                # A file can still be rejected for reasons other than its
                # advertised size. Retry the batch as hosted media instead of
                # falling back to an unrelated third-party file host.
                for index, file in enumerate(batch):
                    if index in hosted:
                        continue
                    # discord.py closes path-backed files even on a failed upload.
                    # The job directory still owns these files until we return.
                    if file.fp.closed:
                        path = getattr(file.fp, "name", None)
                        if not isinstance(path, str) or not os.path.isfile(path):
                            continue
                        file = discord.File(path, filename=file.filename)
                        batch[index] = files[batch_index * 10 + index] = file
                    hosted_file = await self._prepare_file_for_temporary_hosting(file)
                    if hosted_file is not file:
                        batch[index] = hosted_file
                        files[batch_index * 10 + index] = hosted_file
                        file = hosted_file
                    try:
                        hosted[index] = await upload_temporary_media(
                            self.ctx.bot,
                            file.fp,  # type: ignore[arg-type]
                            file.filename,
                            content_type=mimetypes.guess_type(file.filename)[0],
                            ignore_size_limit=self.ignore_checks,
                        )
                    except TemporaryMediaError as error:
                        self.ctx.bot.logger.warning(
                            "temporary media retry failed: %s", error
                        )
                if not hosted:
                    await send(
                        "Discord rejected the media and temporary hosting was "
                        "unavailable. Try a shorter or smaller file.",
                        ephemeral=self.hidden,
                    )
                    return False
                items = tuple(
                    MediaItem(f.filename, self._file_size(f), hosted[i], False)
                    for i, f in enumerate(batch)
                    if i in hosted
                )
                post = MediaPost(
                    items,
                    self.max_filesize,
                    footer=media_footer(
                        self.ctx.author.mention, sum(item.size for item in items), elapsed
                    ),
                    plain=self.format == "mkv",
                    notice="Discord rejected the upload. These links expire in 30 minutes.",
                )
                await send(
                    **post.render(self.ctx.bot.embedcolor),
                    suppress_embeds=self.format == "mkv",
                    reference=reference if batch_index == 0 else None,
                    ephemeral=self.hidden,
                )

        return True

    async def download(self):
        """Run the complete download/conversion/send workflow with one deadline."""
        with self.ctx.bot.operations.track("downloads"):
            DOWNLOADS_ROOT.mkdir(parents=True, exist_ok=True)
            self._job_dir = tempfile.mkdtemp(prefix=".job-", dir=DOWNLOADS_ROOT)
            self._deadline = asyncio.get_running_loop().time() + DOWNLOAD_TIMEOUT
            try:
                completed = await asyncio.wait_for(
                    self._download_and_send(), timeout=DOWNLOAD_TIMEOUT
                )
                if completed:
                    await record_download(
                        self.ctx, self.url, auto_download=self.auto_download
                    )
            except asyncio.TimeoutError:
                self._cleanup_output()
                await self.ctx.send(
                    f"This download took longer than {DOWNLOAD_TIMEOUT_MINUTES} minutes "
                    "and was stopped. "
                    "Try a shorter video.",
                    ephemeral=self.hidden,
                )
            finally:
                if self._job_dir is not None:
                    shutil.rmtree(self._job_dir, ignore_errors=True)
                    self._job_dir = None
                    self._cookie_file = None

    async def _review_waveform(self, file: discord.File) -> discord.File:
        """Make audio visible in the existing video review player, never in downloads."""
        source = getattr(file.fp, "name", None)
        if not isinstance(source, str):
            raise DownloadError("I couldn't read the audio file for review.")
        output = os.path.splitext(source)[0] + ".mp4"
        async with self.ctx.bot.media_semaphore:
            _, duration = await self._probe_media(source)
            if not 0 < duration <= 3600:
                raise DownloadError("Audio uploads need a known duration of up to one hour.")
            proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-y", *FILE_INPUT, "-i", source,
                "-filter_complex",
                "[0:a:0]showwaves=s=640x240:mode=cline:colors=0x9caaff:rate=15,format=yuv420p[v]",
                "-map", "[v]", "-map", "0:a:0", "-map_metadata", "-1",
                "-c:v", "libx264", "-threads", "2", "-preset", "veryfast", "-crf", "25",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart",
                "-fs", str(self.max_filesize), output,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            await self._communicate_with_timeout(proc)
            if proc.returncode or not os.path.isfile(output):
                raise DownloadError("I couldn't prepare this audio for video review.")
            if os.path.getsize(output) >= self.max_filesize:
                raise DownloadError("The audio visualization exceeds the upload limit.")
        return discord.File(output)

    @asynccontextmanager
    async def processing_files(
        self, *, max_bytes: int, timeout: float, for_review: bool = False
    ) -> AsyncIterator[list[discord.File]]:
        """Keep local gallery files alive only while a consumer is using them."""
        with self.ctx.bot.operations.track("downloads"):
            DOWNLOADS_ROOT.mkdir(parents=True, exist_ok=True)
            self.max_filesize = max_bytes
            self._job_dir = tempfile.mkdtemp(prefix=".effect-job-", dir=DOWNLOADS_ROOT)
            deadline = min(DOWNLOAD_TIMEOUT, max(1.0, timeout))
            self._deadline = asyncio.get_running_loop().time() + deadline
            files: list[discord.File] = []
            try:
                try:
                    files = await asyncio.wait_for(self._download_all(), timeout=deadline)
                except asyncio.TimeoutError as error:
                    raise DownloadError(
                        f"This media download took longer than {deadline:g} seconds."
                    ) from error
                if not files:
                    raise DownloadError("No media was found on that page.")
                if for_review:
                    for index, file in enumerate(files):
                        if os.path.splitext(file.filename)[1].lower() in AUDIO_SUFFIXES:
                            files[index] = await self._review_waveform(file)
                            file.close()
                yield files
            finally:
                for file in files:
                    file.close()
                shutil.rmtree(self._job_dir, ignore_errors=True)
                self._job_dir = None
                self._cookie_file = None

    async def download_for_processing(
        self,
        *,
        max_bytes: int = 50 * 1024 * 1024,
        timeout: float = 60,
        for_review: bool = False,
    ) -> tuple[bytes, str]:
        """Single-input effects consume only the first item in a gallery."""
        async with self.processing_files(
            max_bytes=max_bytes, timeout=timeout, for_review=for_review
        ) as files:
            first = files[0]
            return await self._file_to_bytes(first), os.path.basename(first.filename)

    @staticmethod
    def _file_size(file: discord.File) -> int:
        fp: Any = file.fp
        try:
            return int(os.fstat(fp.fileno()).st_size)
        except (AttributeError, OSError, ValueError):
            current = fp.tell()
            fp.seek(0, os.SEEK_END)
            size = fp.tell()
            fp.seek(current)
            return int(size)

    @to_thread
    def _file_to_bytes(self, file: discord.File) -> bytes:
        fp: BufferedReader | BytesIO = file.fp  # type: ignore

        if isinstance(fp, (os.PathLike, str)):
            with open(str(fp), "rb") as f:
                return f.read()
        else:
            fp.seek(0)
            return fp.read()
