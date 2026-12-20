"""Unified text-only media uploads for the Fishie review libraries."""

from __future__ import annotations

import asyncio
import mimetypes
import shutil
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import unquote, urlsplit

import discord
from discord.ext import commands

from utils.converters import MediaConverter
from utils.downloads import (
    Downloader,
    is_downloadable_media_page,
    normalize_download_url,
)
from utils.errors import DownloadError
from utils.media_sites import is_audio_source, media_site
from utils.media_sources import UnsupportedShortLink

from .post import POST_EXTENSIONS, PostCommands
from .upload_limits import consume_manual_uploads, manual_upload_lock
from .upload_progress import UploadProgress
from .video import VIDEO_EXTENSIONS, VideoCommands

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


_MAX_PROBE_BYTES = 500 * 1024 * 1024


class LocalMediaAttachment:
    """Attachment-shaped wrapper for media downloaded while classifying a URL."""

    def __init__(
        self,
        path: Path,
        *,
        filename: str,
        source_url: str,
        content_type: str,
        size: int,
    ) -> None:
        self.path = path
        self.filename = filename
        self.url = source_url
        self.content_type = content_type
        self.size = size

    async def save(
        self,
        destination: str | Path,
        *,
        seek_begin: bool = True,
        use_cached: bool = False,
    ) -> None:
        """Match the subset of ``discord.Attachment.save`` used by uploads."""

        del seek_begin, use_cached
        destination_path = Path(destination)
        await asyncio.to_thread(shutil.copyfile, self.path, destination_path)

    async def to_file(
        self,
        *,
        use_cached: bool = False,
        spoiler: bool = False,
    ) -> discord.File:
        del use_cached
        return discord.File(self.path, filename=self.filename, spoiler=spoiler)


class UploadCommands:
    """Expose one text command that routes media to the right review library."""

    bot: Fishie

    @staticmethod
    def _kind_from_filename(filename: str) -> str | None:
        suffix = Path(unquote(filename)).suffix.casefold()
        if suffix in VIDEO_EXTENSIONS:
            return "video"
        if suffix in POST_EXTENSIONS:
            return "post"
        return None

    @classmethod
    def _kind_from_url(cls, url: str) -> str | None:
        if is_downloadable_media_page(url) and media_site(url) not in {"klipy", "tenor"}:
            return None
        kind = cls._kind_from_filename(urlsplit(url).path)
        if kind is not None:
            return kind
        hostname = (urlsplit(url).hostname or "").casefold().rstrip(".")
        if hostname == "klipy.com" or hostname.endswith(".klipy.com"):
            return "post"
        if hostname == "tenor.com" or hostname.endswith(".tenor.com"):
            return "post"
        if media_site(url) == "giphy":
            return "post"
        return None

    async def _send_upload_error(self, ctx: Context, message: str) -> None:
        await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())

    async def _route_attachment(
        self,
        ctx: Context,
        attachment: Any,
        kind: str | None = None,
        *,
        allowed_media: set[str] | None = None,
        progress: UploadProgress | None = None,
    ) -> None:
        progress = progress or UploadProgress(ctx, 1)
        selected = kind
        if selected is None:
            if VideoCommands._is_video(attachment):
                selected = "video"
            elif PostCommands._is_post_attachment(attachment):
                selected = "post"
        if allowed_media is not None:
            media_type = "videos" if selected == "video" else None
            if selected == "post":
                filename = str(getattr(attachment, "filename", "")).casefold()
                media_type = "gifs" if filename.endswith(".gif") else "images"
            if media_type is not None and media_type not in allowed_media:
                await progress.exclude()
                return
        if selected == "video":
            await progress.submit(
                "video",
                cast(VideoCommands, self)._submit_video(ctx, attachment=attachment),
            )
        elif selected == "post":
            await progress.submit(
                "post",
                cast(PostCommands, self)._submit_post(
                    ctx, attachment=attachment, allowed_media=allowed_media
                ),
            )
        else:
            await progress.skip("That file is not a supported video, image, or GIF.")

    async def _route_url(
        self,
        ctx: Context,
        url: str,
        *,
        allowed_media: set[str] | None = None,
        progress: UploadProgress | None = None,
    ) -> None:
        progress = progress or UploadProgress(ctx, 1)
        source_url = normalize_download_url(url.strip().strip("<>"))
        kind = self._kind_from_url(source_url)
        if kind == "video":
            if allowed_media is not None and "videos" not in allowed_media:
                await progress.exclude()
                return
            await progress.submit(
                "video",
                cast(VideoCommands, self)._submit_video(ctx, video_url=source_url),
            )
            return
        if kind == "post":
            direct_suffix = Path(urlsplit(source_url).path).suffix.casefold()
            direct_media_type = (
                "gifs"
                if direct_suffix == ".gif"
                else "images"
                if direct_suffix in POST_EXTENSIONS
                else None
            )
            if allowed_media is not None and not ({"images", "gifs"} & allowed_media):
                await progress.exclude()
                return
            if (
                direct_media_type is not None
                and allowed_media is not None
                and direct_media_type not in allowed_media
            ):
                await progress.exclude()
                return
            await progress.submit(
                "post",
                cast(PostCommands, self)._submit_post(
                    ctx, media_url=source_url, allowed_media=allowed_media
                ),
            )
            return

        # Direct URLs are intentionally not restricted to the downloader's
        # page allow-list. A user may submit a CDN URL (or a converter such as
        # gifconvert.vxtwitter.com) that is not a site page but still returns a
        # real media file. Download and classify it through the same bounded,
        # public-URL checks used by the dedicated upload commands.
        if not (is_downloadable_media_page(source_url) or is_audio_source(source_url)):
            await self._route_direct_url(
                ctx, source_url, allowed_media=allowed_media, progress=progress
            )
            return

        # Reuse the downloaded paths: never load an entire 500 MB album into RAM.
        downloader = Downloader(ctx, source_url, hidden=True)
        try:
            async with downloader.processing_files(
                max_bytes=_MAX_PROBE_BYTES, timeout=300, for_review=True
            ) as files:
                entries: list[tuple[str, LocalMediaAttachment]] = []
                for file in files:
                    name = getattr(file.fp, "name", None)
                    if not isinstance(name, str):
                        raise DownloadError("The downloaded file could not be opened for review.")
                    path = Path(name)
                    suffix = path.suffix.casefold()
                    if suffix == ".avif":
                        path, _ = await asyncio.to_thread(PostCommands._convert_avif_to_png, path)
                        suffix = ".png"
                    kind = self._kind_from_filename(path.name)
                    if kind is None:
                        continue
                    media_type = "videos" if kind == "video" else "gifs" if suffix == ".gif" else "images"
                    if allowed_media is not None and media_type not in allowed_media:
                        continue
                    entries.append((kind, LocalMediaAttachment(
                        path,
                        filename=path.name,
                        source_url=source_url,
                        content_type=mimetypes.guess_type(path.name)[0] or "",
                        size=path.stat().st_size,
                    )))
                if not entries:
                    if allowed_media is not None:
                        await progress.exclude()
                    else:
                        await progress.skip("That link didn't return a supported video, image, or GIF.")
                    return
                if not progress.expand_gallery(len(entries)):
                    await progress.skip("That gallery exceeds the upload limit. Submit fewer items (up to 10 per message, 20 per minute).")
                    return
                for kind, attachment in entries:
                    await self._route_attachment(
                        ctx, attachment, kind, allowed_media=allowed_media, progress=progress
                    )
        except DownloadError as error:
            if allowed_media is not None and isinstance(error, UnsupportedShortLink):
                await progress.exclude()
            else:
                await progress.skip(str(error))
        except OSError:
            await progress.skip("The media could not be prepared for upload.")

    async def _route_direct_url(
        self,
        ctx: Context,
        source_url: str,
        *,
        allowed_media: set[str] | None = None,
        progress: UploadProgress,
    ) -> None:
        """Fetch and route an arbitrary direct public media URL once.

        This is separate from the yt-dlp path because a direct CDN URL does
        not need to be on the downloader's supported-site list. The post
        fetch is attempted first, then the video fetch, with each path
        validating redirects, MIME types, signatures, and the 500 MB limit.
        """

        # gifconvert.vxtwitter.com returns an animated AVIF container whose
        # default Discord rendering is only the first frame. Let the post
        # resolver use the embedded source video and encode a real GIF.
        if PostCommands._gif_converter_source(source_url) is not None:
            if allowed_media is not None and "gifs" not in allowed_media:
                await progress.exclude()
                return
            await progress.submit(
                "post",
                cast(PostCommands, self)._submit_post(
                    ctx, media_url=source_url, allowed_media=allowed_media
                ),
            )
            return

        temporary: Path | None = None
        try:
            try:
                download_post_url = cast(Any, self)._download_post_url
                temporary, filename, size, returned_url = cast(
                    tuple[Path, str, int, str], await download_post_url(source_url)
                )
                kind = "post"
            except commands.BadArgument as post_error:
                try:
                    temporary, filename, size, returned_url = cast(
                        tuple[Path, str, int, str],
                        await cast(Any, self)._download_video_url(source_url),
                    )
                    kind = "video"
                except commands.BadArgument as video_error:
                    # Keep the more useful media-type error when both bounded
                    # probes reject the response. Do not expose a generic
                    # unsupported-site error for a valid direct URL.
                    message = str(video_error) or str(post_error)
                    raise commands.BadArgument(message) from video_error

            if temporary is None:
                raise commands.BadArgument("The media could not be prepared.")
            suffix = Path(filename).suffix.casefold()
            content_type = mimetypes.guess_type(filename)[0] or (
                "image/gif"
                if kind == "post" and suffix == ".gif"
                else "image/png"
                if kind == "post"
                else "video/mp4"
            )
            attachment = LocalMediaAttachment(
                temporary,
                filename=filename,
                source_url=returned_url,
                content_type=content_type,
                size=size,
            )
            await self._route_attachment(
                ctx, attachment, kind, allowed_media=allowed_media, progress=progress
            )
        except commands.BadArgument as error:
            await progress.skip(str(error))
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    async def _reply_upload_sources(
        self, ctx: Context
    ) -> tuple[list[Any], list[str], discord.Message | None]:
        replied = await self._reply_message(ctx)  # type: ignore[attr-defined]
        if replied is None:
            return [], [], None
        if self._is_library_response(replied, "video") or self._is_library_response(  # type: ignore[attr-defined]
            replied, "post"
        ):
            await ctx.send(
                "no",
                delete_after=3,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return [], [], replied
        urls: list[str] = []
        attachments = [
            candidate
            for candidate in MediaConverter._message_attachments(replied)
            if not isinstance(candidate, Mapping)
            and (
                VideoCommands._is_video(cast(Any, candidate))
                or PostCommands._is_post_attachment(cast(Any, candidate))
            )
        ]
        for candidate in MediaConverter._message_attachments(replied):
            if isinstance(candidate, Mapping):
                url = MediaConverter._attachment_url(candidate)
                if url and url not in urls:
                    urls.append(normalize_download_url(url))
        if attachments or urls:
            return attachments, urls, replied
        page = MediaConverter.message_gif_page(replied)
        if page:
            # Keep the original URL until the post/video routing decision.
            return [], [page], replied
        try:
            url = await MediaConverter()._message_content_media_url(ctx, replied)
        except commands.BadArgument:
            url = None
        if url:
            normalized = normalize_download_url(url)
            if normalized not in urls:
                urls.append(normalized)
            return [], urls, replied
        embedded_url = MediaConverter._message_media_url(replied)
        if embedded_url:
            normalized = normalize_download_url(embedded_url)
            if normalized not in urls:
                urls.append(normalized)
        return [], urls, replied

    @cast(Any, commands.command)(name="upload")
    async def upload(self, ctx: Context, *, media: str | None = None) -> None:
        """Submit up to ten media files for review. Audio links become waveform videos."""

        lock = manual_upload_lock(ctx)
        if lock.locked():
            await ctx.send(
                "Another upload is already being processed for you. Please wait for it to finish.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        with ctx.bot.operations.track("uploads"):
            async with lock:
                await self._upload_impl(ctx, media)

    async def _upload_impl(self, ctx: Context, media: str | None = None) -> None:
        """Process a unified manual upload while the caller owns its lock."""

        async with ctx.typing():
            message = getattr(ctx, "message", None)
            attachments = [
                candidate
                for candidate in getattr(message, "attachments", ())
                if isinstance(candidate, discord.Attachment)
            ]
            if media and attachments:
                await self._send_upload_error(
                    ctx,
                    "Provide either a media URL or an attachment, not both.",
                )
                return
            urls: list[str] = []
            if media:
                urls = list(MediaConverter._message_urls(media)) or [media.strip()]
                if len(urls) > 10:
                    await self._send_upload_error(
                        ctx, "You can upload at most 10 URLs at a time."
                    )
                    return
            elif not attachments:
                attachments, urls, _ = await self._reply_upload_sources(ctx)

            total = len(attachments) + len(urls)
            if not total:
                await self._send_upload_error(
                    ctx,
                    "Attach or reply to a video, image, or GIF, or provide a media URL.",
                )
                return
            retry_after = consume_manual_uploads(ctx, total)
            if retry_after:
                await self._send_upload_error(
                    ctx,
                    f"You can upload up to 20 media files per minute. Try again in {retry_after:.0f} seconds.",
                )
                return

            progress = UploadProgress(ctx, total)
            for attachment in attachments:
                await self._route_attachment(ctx, attachment, progress=progress)
            for url in urls:
                await self._route_url(ctx, url, progress=progress)
