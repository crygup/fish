"""Keep media decoders offline. Playlists are not standalone media files."""

from __future__ import annotations

from pathlib import Path

# These are demuxer names, not file extensions. In particular, untrusted
# inputs must never select HLS, DASH, concat or another manifest reader.
MEDIA_FORMATS = (
    "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,ogg,wav,flac,mp3,"
    "aac,ac3,eac3,mpeg,mpegts,asf,aiff,ape,amr,opus,mpc,wv,au,caf,"
    "gif,apng,webp_anim,image2,image2pipe,jpeg_pipe,png_pipe,webp_pipe,"
    "bmp_pipe,tiff_pipe,avif,heif,jpegxl_pipe,qoi_pipe"
)
FILE_INPUT = ("-protocol_whitelist", "file", "-format_whitelist", MEDIA_FORMATS)
PIPE_INPUT = ("-protocol_whitelist", "pipe", "-format_whitelist", MEDIA_FORMATS)


def restricted_inputs(command: list[str]) -> list[str]:
    """Apply input options separately to every local file or stdin input."""
    tool = Path(command[0]).name
    if tool == "ffprobe":
        return [command[0], *FILE_INPUT, *command[1:]]
    if tool != "ffmpeg":
        return command
    result: list[str] = []
    start = 1
    for index, value in enumerate(command):
        if value == "-i":
            source = command[index + 1]
            options = command[start:index]
            fmt = options[options.index("-f") + 1] if "-f" in options else None
            pipe = source in ("-", "pipe:", "pipe:0")
            if tuple(options[-len(FILE_INPUT):]) == FILE_INPUT:
                # MediaEdit arguments can be used directly or via this helper.
                pass
            elif fmt in ("rawvideo", "concat"):
                # Only explicitly generated pixel buffers and internal frame
                # lists use these formats. Never enable them for auto-detection.
                result.extend(("-protocol_whitelist", "pipe" if pipe else "file"))
            else:
                result.extend(PIPE_INPUT if pipe else FILE_INPUT)
            start = index + 2
        result.append(value)
    return result
