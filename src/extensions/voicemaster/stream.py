"""Pass remote audio to an offline decoder, never a URL to FFmpeg."""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import tempfile
from pathlib import Path
from urllib.parse import urljoin

import aiohttp
import discord
from discord.ext import commands

from utils.ffmpeg import FILE_INPUT, PIPE_INPUT
from utils.network import (
    REDIRECT_STATUSES,
    PublicTCPConnector,
    validate_connected_peer,
    validate_public_url,
)

_MAX_BYTES = 512 * 1024 * 1024
_MAX_SEEKABLE_BYTES = 128 * 1024 * 1024
_SEEKABLE_SLOTS = asyncio.Semaphore(2)
_HEADERS = {"user-agent", "accept", "accept-language", "origin", "referer"}


async def _open(
    session: aiohttp.ClientSession, url: str, headers: dict[str, str]
) -> aiohttp.ClientResponse:
    for _ in range(6):
        await validate_public_url(url)
        response = await session.get(url, headers=headers, allow_redirects=False)
        # PublicTCPConnector has checked the actual socket even if aiohttp
        # already returned it to the pool for a small response.
        validate_connected_peer(response, allow_missing_peer=True)
        if response.status in REDIRECT_STATUSES and response.headers.get("Location"):
            url = urljoin(url, response.headers["Location"])
            response.close()
            continue
        if response.status not in (200, 206):
            raise commands.BadArgument(f"The audio server returned HTTP {response.status}.")
        if (response.content_length or 0) > _MAX_BYTES:
            raise commands.BadArgument("That audio source is too large to play.")
        return response
    raise commands.BadArgument("The audio link redirected too many times.")


class _Reader(io.BufferedIOBase):
    """discord.py asks for the next chunk on a dedicated pipe writer thread."""

    def __init__(self, response: aiohttp.ClientResponse, prefix: bytes) -> None:
        self.loop = asyncio.get_running_loop()
        self.content = response.content
        self.prefix = prefix
        self.remaining = _MAX_BYTES - len(prefix)

    def read(self, size: int | None = -1, /) -> bytes:
        if self.prefix:
            count = size if size and size > 0 else len(self.prefix)
            chunk, self.prefix = self.prefix[:count], self.prefix[count:]
            return chunk
        if not self.remaining or self.loop.is_closed():
            return b""
        count = min(self.remaining, size if size and size > 0 else 65536)
        pending = asyncio.run_coroutine_threadsafe(self.content.read(count), self.loop)
        try:
            chunk = pending.result(timeout=30)
        except (aiohttp.ClientError, OSError, concurrent.futures.CancelledError):
            pending.cancel()
            return b""
        self.remaining -= len(chunk)
        return chunk


class _SeekableAudio(discord.FFmpegPCMAudio):
    """Some MP4s put the track index at EOF and cannot be decoded over stdin."""

    _directory: tempfile.TemporaryDirectory[str] | None = None

    @classmethod
    async def download(cls, response: aiohttp.ClientResponse, prefix: bytes, offset: float) -> _SeekableAudio:
        if (response.content_length or 0) > _MAX_SEEKABLE_BYTES or _SEEKABLE_SLOTS.locked():
            raise commands.BadArgument("This video needs buffering. Try an audio-only file.")
        directory = tempfile.TemporaryDirectory(prefix="fishie-play-")
        await _SEEKABLE_SLOTS.acquire()
        try:
            path = Path(directory.name) / "media.mp4"
            with path.open("wb") as file:
                file.write(prefix)
                async for chunk in response.content.iter_chunked(256 * 1024):
                    if file.tell() + len(chunk) > _MAX_SEEKABLE_BYTES:
                        raise commands.BadArgument("This video is too large to buffer.")
                    await asyncio.to_thread(file.write, chunk)
            return cls(directory, path, offset)
        except BaseException:
            directory.cleanup()
            _SEEKABLE_SLOTS.release()
            raise

    def __init__(self, directory: tempfile.TemporaryDirectory[str], path: Path, offset: float):
        self._loop = asyncio.get_running_loop()
        super().__init__(
            str(path), before_options=" ".join(FILE_INPUT) + f" -ss {offset:.3f}",
            options="-vn -sn -dn -t 3600 -loglevel error",
        )
        self._directory = directory

    def cleanup(self) -> None:
        super().cleanup()
        if self._directory is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._release)

    def _release(self) -> None:
        if self._directory is not None:
            directory, self._directory = self._directory, None
            _SEEKABLE_SLOTS.release()
            directory.cleanup()


class RemoteAudio(discord.FFmpegPCMAudio):
    @classmethod
    async def open(cls, url: str, headers: dict[str, str], offset: float = 0) -> discord.FFmpegPCMAudio:
        safe_headers = {
            key: value for key, value in headers.items()
            if key.lower() in _HEADERS and "\r" not in value and "\n" not in value
        }
        session = aiohttp.ClientSession(
            connector=PublicTCPConnector(),
            cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=20),
        )
        try:
            async with asyncio.timeout(25):
                response = await _open(session, url, safe_headers)
                try:
                    prefix = await response.content.readexactly(4096)
                except asyncio.IncompleteReadError as error:
                    prefix = error.partial
                if (
                    prefix[4:8] in (b"ftyp", b"wide", b"mdat", b"free")
                    and b"mdat" in prefix
                    and b"moov" not in prefix.partition(b"mdat")[0]
                ):
                    try:
                        return await _SeekableAudio.download(response, prefix, offset)
                    finally:
                        await session.close()
            return cls(session, response, prefix, offset)
        except BaseException:
            await session.close()
            raise

    def __init__(self, session: aiohttp.ClientSession, response: aiohttp.ClientResponse, prefix: bytes, offset: float):
        self._session = session
        self._reader = _Reader(response, prefix)
        super().__init__(
            self._reader,
            pipe=True,
            before_options=" ".join(PIPE_INPUT),
            options=f"-ss {offset:.3f} -vn -sn -dn -t 3600 -loglevel error",
        )

    def cleanup(self) -> None:
        if not self._reader.loop.is_closed() and not self._session.closed:
            asyncio.run_coroutine_threadsafe(self._session.close(), self._reader.loop)
        super().cleanup()
