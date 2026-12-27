"""Time and size options shared by media effects and download variants."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

from .ffmpeg import FILE_INPUT


def seconds(value: str) -> float:
    """Parse seconds, M:SS.s or H:MM:SS.s."""
    if not re.fullmatch(r"(?:\d{1,5}:){0,2}\d{1,6}(?:\.\d{1,6})?", value):
        raise ValueError("Use seconds or a timestamp like 1:23.5.")
    parts = [float(v) for v in value.split(":")]
    if any(v >= 60 for v in parts[1:]):
        raise ValueError("Minutes and seconds after a colon must be below 60.")
    return sum(v * 60**i for i, v in enumerate(reversed(parts)))


def format_file_size(size: int, *, compact: bool = False) -> str:
    for divisor, unit in ((1024**3, "GB"), (1024**2, "MB"), (1024, "KB")):
        if size >= divisor:
            precision = 1 if compact else 2
            return f"{size / divisor:.{precision}f} {unit}"
    return f"{size} B"


def compression_reply_size(argument: str) -> str | None:
    """Match only references to attached or replied media, not normal flags."""
    match = re.fullmatch(
        r"(?:(?P<intense>the (?:hell|shit|fuck) out of) )?"
        r"(?:it|this|that|(?:the|this|that) (?:video|clip|file|picture|image))"
        r"(?: (?P<strong>hard|as much as possible))?"
        r"(?: (?:down )?(?:(?:to|under|below) )?(?P<size>\d{1,4}(?:\.\d{1,4})? ?(?:[km]i?b)?))?"
        r"(?: for me)?(?:,? (?:please|pls|plz))?[.!?]*",
        argument.strip(),
        re.I,
    )
    if not match:
        return None
    return match["size"] or (
        "strong" if match["intense"] or match["strong"] else "auto"
    )


def size_bytes(value: str) -> int:
    match = re.fullmatch(
        r"(\d{1,4}(?:\.\d{1,4})?)\s*(kb|mb|kib|mib)?", value.strip(), re.I
    )
    if not match:
        raise ValueError("Specify a target file size, e.g. 8mb or 500kb.")
    limit = round(
        float(match[1])
        * (1024 if (match[2] or "").lower().startswith("k") else 1024**2)
    )
    if not 64 * 1024 <= limit <= 500 * 1024**2:
        raise ValueError("Target size must be between 64 KB and 500 MB.")
    return limit


@dataclass(frozen=True, slots=True)
class MediaEdit:
    start: float = 0
    end: float | None = None
    last: float | None = None
    mute: bool = False
    limit: int | None = None

    @classmethod
    def parse(
        cls,
        start: str | None,
        end: str | None,
        last: str | None,
        mute: bool,
        limit: int | None,
    ) -> MediaEdit:
        if last is not None and (start is not None or end is not None):
            raise ValueError("Use -last on its own, without -start or -end.")
        a = seconds(start or "0")
        b = seconds(end) if end is not None else None
        tail = seconds(last) if last is not None else None
        if b is not None and b <= a or tail == 0:
            raise ValueError("The clip must have a positive duration.")
        return cls(a, b, tail, mute, limit)

    def range(self, total: float) -> tuple[float, float]:
        if not math.isfinite(total) or total <= 0:
            raise ValueError("Couldn't read the duration of this file.")
        start = max(0, total - self.last) if self.last else self.start
        length = min(total, self.end or total) - start
        if length <= 0:
            raise ValueError("The start time is past the end of the media.")
        return start, length

    def arguments(
        self,
        src: str,
        dst: str,
        fmt: str,
        duration: float,
        audio: bool,
        attempt: int,
        *,
        keep_resolution: bool = False,
    ) -> list[str]:
        start, length = self.range(duration)
        args = [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-y",
            "-ss",
            f"{start:.6f}",
            *FILE_INPUT,
            "-i",
            src,
            "-t",
            f"{length:.6f}",
            "-map_metadata",
            "-1",
            "-threads",
            "2",
        ]
        rate = (
            min(
                8_000_000,
                int(self.limit * 8 / length * (0.88 if not attempt else 0.64)),
            )
            if self.limit
            else 0
        )
        if fmt == "mp3":
            if self.mute or not audio:
                raise ValueError("MP3 output requires audio and cannot use -mute.")
            options = [
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                f"{max(16, min(192, rate // 1000 if self.limit else 192))}k",
            ]
        elif fmt == "gif":
            if length > 30.001:
                raise ValueError(
                    "GIFs are limited to 30 seconds. Set -start and -end or -last."
                )
            width, fps = (320, 8) if attempt else (540, 15)
            options = [
                "-an",
                "-vf",
                f"trim=duration={length:.6f},fps={fps},scale='min({width},iw)':-1:flags=lanczos,split[a][b];[a]palettegen[p];[b][p]paletteuse=dither=bayer",
                "-loop",
                "0",
            ]
        else:
            webm = fmt == "webm"
            options = [
                "-map",
                "0:v:0",
                "-c:v",
                "libvpx-vp9" if webm else "libx264",
                "-pix_fmt",
                "yuv420p",
            ]
            options += (
                ["-deadline", "realtime", "-cpu-used", "5"]
                if webm
                else ["-preset", "veryfast"]
            )
            audio_rate = 0
            if audio and not self.mute:
                audio_rate = max(24000, min(96000, rate // 6)) if self.limit else 128000
                options += [
                    "-map",
                    "0:a:0",
                    "-c:a",
                    "libopus" if webm else "aac",
                    "-b:a",
                    str(audio_rate),
                ]
            else:
                options += ["-an"]
            # H.264 with 4:2:0 needs even dimensions. Padding avoids cropping
            # or resizing the picture when only the bitrate needs to change.
            video_filter = "pad=ceil(iw/2)*2:ceil(ih/2)*2"
            if self.limit:
                target = rate - audio_rate
                if target < 24000:
                    raise ValueError(
                        "That size is too small. Shorten the clip or raise the target."
                    )
                if not keep_resolution:
                    edge = 360 if target < 500000 else 720 if target < 1500000 else 1080
                    video_filter = (
                        f"scale='min({edge},iw)':'min({edge},ih)':"
                        "force_original_aspect_ratio=decrease:force_divisible_by=2"
                    )
                options += [
                    "-b:v",
                    str(target),
                    "-maxrate",
                    str(target),
                    "-bufsize",
                    str(target),
                ]
            else:
                options += ["-crf", "30" if webm else "21"]
            options += ["-vf", video_filter]
            if fmt == "mp4":
                options += ["-movflags", "+faststart"]
        return [*args, *options, dst]
