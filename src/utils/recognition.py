"""Explicit media input for third-party recognition; never scan channel history."""

from __future__ import annotations

import asyncio
import subprocess
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import aiohttp
import discord
from discord.ext import commands

from utils.ffmpeg import FILE_INPUT

from .converters import MediaConverter, is_gif_page, resolve_gif_page
from .network import fetch_public_bytes, refresh_discord_attachment_url

if TYPE_CHECKING:
    from extensions.context import Context


async def _source(
    ctx: Context, media: str | None, attachment: discord.Attachment | None
) -> str:
    if attachment:
        return attachment.url
    if media:
        return media.strip().strip("<>")
    message = ctx.message
    if not message.attachments and (ref := message.reference) and ref.message_id:
        try:
            message = await ctx.fetch_message(ref.message_id)
        except discord.HTTPException:
            raise commands.BadArgument(
                "I couldn't read the replied-to message."
            ) from None
    if message.attachments:
        return message.attachments[0].url
    if message is not ctx.message:
        page = MediaConverter.message_gif_page(message)
        if page:
            return page
        for embed in message.embeds:
            if embed.video and embed.video.url:
                return embed.video.url
        urls = MediaConverter._message_media_urls(
            message
        ) or MediaConverter._message_urls(message.content)
        if urls:
            return urls[0]
    raise commands.BadArgument(
        "Attach a file, reply to media, or provide a direct media URL."
    )


def _sample(data: bytes, audio: bool) -> bytes:
    # A seekable input also handles MP4s with the metadata at the end.
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "media"
        path.write_bytes(data)
        # Decode mono 16 kHz PCM once for ordinary clips. For long recordings,
        # seek to the three regions instead of decoding minutes of unused audio.
        inputs = [*FILE_INPUT, "-i", str(path)]
        if audio:
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-max_alloc",
                    "100000000",
                    *FILE_INPUT,
                    "-select_streams",
                    "a:0",
                    "-show_entries",
                    "stream=duration:format=duration",
                    "-of",
                    "csv=p=0",
                    str(path),
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=4,
            )
            duration = next(
                (
                    float(line)
                    for line in probe.stdout.splitlines()
                    if line.replace(b".", b"", 1).isdigit()
                ),
                0.0,
            )
            if 240 < duration < 1_000_000:
                # The resulting 96 s preview keeps the original quarter marks
                # at 24, 48 and 72 s, with extra audio to move around silence.
                inputs = []
                for start, length in (
                    (duration / 4 - 24, 36),
                    (duration / 2 - 12, 24),
                    (duration * 3 / 4 - 12, 36),
                ):
                    inputs.extend(
                        [
                            "-ss",
                            str(start),
                            "-t",
                            str(length),
                            *FILE_INPUT,
                            "-i",
                            str(path),
                        ]
                    )
                inputs.extend(
                    [
                        "-filter_complex_threads",
                        "1",
                        "-filter_complex",
                        "[0:a:0][1:a:0][2:a:0]concat=n=3:v=0:a=1",
                    ]
                )
        # Bound decoded bytes even if duration metadata is missing or incorrect.
        output = (
            ["-vn", "-t", "240", "-ac", "1", "-ar", "16000", "-f", "s16le"]
            if audio
            else [
                "-an",
                "-frames:v",
                "1",
                "-vf",
                "scale=960:540:force_original_aspect_ratio=decrease",
                "-c:v",
                "mjpeg",
                "-q:v",
                "2",
                "-f",
                "image2pipe",
            ]
        )
        result = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-max_alloc",
                "100000000",
                "-threads",
                "2",
                "-filter_threads",
                "1",
                *inputs,
                *output,
                "pipe:1",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=12,
        )
    if not result.stdout:
        raise ValueError
    if audio and len(result.stdout) < 3 * 32000:
        raise commands.BadArgument(
            "Please use a clip with at least three seconds of audio."
        )
    return result.stdout


async def still_frame(data: bytes) -> bytes:
    """Decode a single frame without storing it or sending it to a service."""
    try:
        return await asyncio.to_thread(_sample, data, False)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise commands.BadArgument("I couldn't read a frame from that media.") from error


async def sample(
    ctx: Context,
    media: str | None,
    attachment: discord.Attachment | None,
    *,
    audio: bool,
    max_bytes: int = 32 * 1024 * 1024,
) -> bytes:
    """Return a single frame or an audio sample from the requested media."""
    url = await _source(ctx, media, attachment)
    async with ctx.bot.media_semaphore:
        try:
            async with asyncio.timeout(18):
                # Trace needs a frame from the media, not the GIF sharing page.
                # Resolve only the chosen URL; never fall back to channel history.
                if audio and is_gif_page(url):
                    raise commands.BadArgument(
                        "GIFs don't contain audio. Try a video with sound instead."
                    )
                url = await resolve_gif_page(ctx, url, prefer_video=True)
                url = await refresh_discord_attachment_url(ctx.bot, url)
                file = await fetch_public_bytes(
                    ctx.session,
                    url,
                    max_bytes=max_bytes,
                    allowed_content_prefixes=(
                        ("audio/", "video/") if audio else ("image/", "video/")
                    ),
                )
            return await asyncio.to_thread(_sample, file.data, audio)
        except (
            aiohttp.ClientError,
            OSError,
            TimeoutError,
            ValueError,
            subprocess.SubprocessError,
        ):
            prompt = "audio or a video with sound" if audio else "a clear screenshot"
            raise commands.BadArgument(
                f"I couldn't read that file. Try uploading {prompt}."
            ) from None
