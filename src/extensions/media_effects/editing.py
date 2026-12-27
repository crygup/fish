"""Additional bounded media operations, shared by standalone commands and run."""

from __future__ import annotations

import random
import re
import tempfile
from io import BytesIO
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageOps

from utils.media_edits import MediaEdit, seconds

from .animations import _canvas_size, animate, export_frames, set_loop
from .processing import (
    EffectResult,
    MediaProbe,
    NotPillowMedia,
    _load_image_frames,
    _probe_path,
    _run,
    _save_frames,
    _video_command_output,
)
from .runtime import cancellable_to_thread as to_thread

LOOKS = {"vhs", "crt", "datamosh", "trails", "ghost"}
ANDROID_AUDIO = (
    "highpass=f=250,lowpass=f=3200,aresample=8000,"
    "aformat=sample_fmts=u8:channel_layouts=mono,aresample=24000"
)
GENERATORS = {
    "rainbow",
    "shake",
    "wave",
    "ripple",
    "disintegrate",
    "dvd",
    "jump",
    "pendulum",
    "typewriter",
    "morph",
    "slideshow",
}


def _look(
    frames: list[Image.Image], effect: str, *, chance: int = 35, repeat: int = 3
) -> list[Image.Image]:
    w, h = frames[0].size
    if w * h > 4_000_000 or w * h * len(frames) > 40_000_000:
        raise ValueError(
            "Resize or shorten this animation: use up to 4 million pixels per frame and 40 million total."
        )
    y, x = np.indices((h, w), dtype=np.float32)
    result = []
    rng = np.random.default_rng(16)
    last = None
    flow = None
    remaining = 0
    for i, frame in enumerate(frames):
        source = np.asarray(frame)
        if effect in {"trails", "ghost", "datamosh"} and len(frames) == 1:
            raise ValueError(f"{effect} needs a video or animated image.")
        if effect == "datamosh":
            # GIFs have no motion packets. Reuse block vectors for each burst.
            gray = cv2.cvtColor(source, cv2.COLOR_RGBA2GRAY)
            arr = source
            if not i % 18:
                remaining = 0
            elif last is not None and not remaining and rng.random() < chance / 100:
                flow = cv2.calcOpticalFlowFarneback(
                    gray,
                    last,
                    np.empty((h, w, 2), dtype=np.float32),
                    0.5,
                    3,
                    17,
                    3,
                    5,
                    1.2,
                    0,
                )
                blocks = cv2.resize(
                    flow,
                    (max(1, w // 12), max(1, h // 12)),
                    interpolation=cv2.INTER_AREA,
                )
                flow = cv2.resize(blocks, (w, h), interpolation=cv2.INTER_NEAREST)
                remaining = repeat
            if remaining and flow is not None:
                remaining -= 1
                stale = cv2.remap(
                    np.asarray(result[-1]),
                    x + flow[:, :, 0] * 1.6,
                    y + flow[:, :, 1] * 1.6,
                    cv2.INTER_NEAREST,
                    borderMode=cv2.BORDER_REPLICATE,
                )
                arr = cv2.addWeighted(source, 0.14, stale, 0.86, 0)
            last = gray
        elif effect == "trails":
            arr = (
                cv2.addWeighted(source, 0.35, np.asarray(result[-1]), 0.65, 0)
                if i
                else source
            )
        elif effect == "ghost":
            arr = cv2.addWeighted(
                source, 0.60, np.asarray(frames[max(0, i - 3)]), 0.4, 0
            )
        elif effect == "vhs":
            jitter = rng.normal(0, 1.3, (h, 1)).astype(np.float32)
            arr = cv2.remap(
                source, x + jitter, y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE
            )
            arr[:, :, 0] = np.roll(arr[:, :, 0], 3, axis=1)
            arr[:, :, 2] = np.roll(arr[:, :, 2], -2, axis=1)
            arr[:, :, :3] = np.clip(
                arr[:, :, :3] + rng.normal(0, 12, (h, w, 1)), 0, 255
            )
            arr[::3, :, :3] //= 2
        else:
            dx = x - w / 2
            dy = y - h / 2
            bend = 0.28 * ((dx / w) ** 2 + (dy / h) ** 2)
            arr = cv2.remap(source, x + dx * bend, y + dy * bend, cv2.INTER_LINEAR)
            arr[::2, :, :3] = (arr[::2, :, :3] * 0.63).astype(np.uint8)
        result.append(Image.fromarray(arr))
    return result


def _animation_size(probe: MediaProbe) -> tuple[int, int]:
    scale = min(1, 512 / max(1, probe.width, probe.height))
    w, h = [
        max(2, round(value * scale / 2) * 2) for value in (probe.width, probe.height)
    ]
    return w, h


def _video_frames(
    path: Path, probe: MediaProbe, *, archive: bool = False
) -> tuple[list[Image.Image], list[int]]:
    if not probe.has_video or probe.duration <= 0 or probe.duration > 12:
        raise ValueError("Use a video up to 12 seconds for this animation.")
    w, h = _animation_size(probe)
    pattern = path.with_name("frame%04d.png")
    filters = "fps=12," if not archive else ""
    if archive:
        if probe.width * probe.height > 2_000_000:
            raise ValueError("Resize this video before exporting its frames.")
        w, h = probe.width, probe.height
    limit = min(300, 40_000_000 // (w * h)) if archive else 150
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-vf",
            f"{filters}scale={w}:{h}",
            "-fps_mode",
            "passthrough",
            "-frames:v",
            str(limit + 1),
            str(pattern),
        ]
    )
    files = sorted(path.parent.glob("frame*.png"))
    if not files or len(files) > limit:
        raise ValueError("Too many frames. Try a shorter clip.")
    frames = []
    for file in files:
        with Image.open(file) as opened:
            frames.append(opened.convert("RGBA"))
    # 12 fps expressed in GIF centiseconds, without accumulating timing drift.
    return frames, [80 if i % 3 else 90 for i in range(len(frames))]


def _mosh_packets(data: bytes, chance: int, repeat: int) -> tuple[bytes, int]:
    """Reuse MPEG-4 P-VOPs in place. Never insert frames or replace I-frames."""
    # Only ever parse our bounded, freshly encoded MPEG-4 elementary stream.
    if data.count(b"\x00\x00\x01") > 1024:
        raise ValueError("Too many MPEG-4 headers.")
    codes = list(re.finditer(rb"\x00\x00\x01.", data, flags=re.DOTALL))
    output = bytearray()
    last = remaining = count = 0
    reference = b""
    for i, marker in enumerate(codes):
        if marker[0][-1] != 0xB6:
            continue
        start = marker.start()
        end = codes[i + 1].start() if i + 1 < len(codes) else len(data)
        if end <= start + 4:
            raise ValueError("Incomplete motion frame.")
        count += 1
        output.extend(data[last:start])
        # The first two bits following the VOP code select the coding type.
        if data[start + 4] >> 6 != 1:
            remaining = 0
        if remaining:
            output.extend(reference)
            remaining -= 1
        else:
            reference = data[start:end]
            output.extend(reference)
            if data[start + 4] >> 6 == 1 and random.randrange(100) < chance:
                remaining = repeat
        if len(output) > 24 * 1024**2:
            raise ValueError("Too much motion data.")
        last = end
    if not 1 <= count <= 144:
        raise ValueError("Unexpected frame count.")
    output.extend(data[last:])
    return bytes(output), count


def _datamosh_video(
    path: Path, probe: MediaProbe, chance: int, repeat: int
) -> EffectResult:
    stream = path.with_name("motion.m4v")
    output = path.with_name("motion.mp4")
    w, h = _animation_size(probe)
    limit = 24 * 1024**2
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-vf",
            f"fps=12,scale={w}:{h},setsar=1",
            "-pix_fmt",
            "yuv420p",
            "-c:v",
            "mpeg4",
            "-bf",
            "0",
            "-g",
            "18",
            "-q:v",
            "5",
            "-sc_threshold",
            "1000000000",
            "-t",
            "12",
            "-frames:v",
            "144",
            "-fs",
            str(limit),
            "-f",
            "m4v",
            str(stream),
        ]
    )
    if stream.stat().st_size >= limit:
        raise ValueError("Motion stream is too large.")
    data, frames = _mosh_packets(stream.read_bytes(), chance, repeat)
    # Repeated packets also contain repeated timestamps. Rebuild the clock
    # from frame numbers and map audio directly from the original clip.
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "image2pipe",
            "-framerate",
            "12",
            "-c:v",
            "mpeg4",
            "-i",
            "pipe:0",
            "-i",
            str(path),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0?",
            "-vf",
            "setpts=N/(12*TB)",
            "-r",
            "12",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-t",
            str(probe.duration),
            "-movflags",
            "+faststart",
            str(output),
        ],
        input_data=data,
    )
    result = _probe_path(str(output))
    if result.video_frames != frames or result.has_audio != probe.has_audio:
        raise ValueError("Incomplete datamosh output.")
    return EffectResult(output.read_bytes(), "datamosh.mp4")


def _mosh_settings(options: dict[str, Any]) -> tuple[int, int]:
    chance = int(options.get("chance", 35))
    repeat = int(options.get("repeat", 3))
    if not 0 <= chance <= 100 or not 1 <= repeat <= 10:
        raise ValueError("Use chance from 0 to 100 and repeat from 1 to 10.")
    return chance, repeat


def _video(
    data: bytes,
    path: Path,
    probe: MediaProbe,
    effect: str,
    options: dict[str, Any] | None = None,
) -> EffectResult:
    if effect == "normalize":
        if not probe.has_audio:
            raise ValueError("This file has no audio to normalize.")
        return _video_command_output(
            data,
            filename=effect,
            audio_filter="loudnorm=I=-16:LRA=11:TP=-1.5,aformat=sample_rates=48000:channel_layouts=stereo",
            output_extension="mp4" if probe.has_video else "mp3",
            copy_video=probe.can_copy_video_to_discord_mp4,
            media_probe=probe,
        )
    if effect == "android":
        if probe.has_video or not probe.has_audio:
            raise ValueError("Provide an audio clip.")
        return _video_command_output(
            data,
            filename=effect,
            audio_filter=ANDROID_AUDIO,
            output_extension="mp3",
            media_probe=probe,
        )
    if effect == "boomerang" and not probe.has_video and probe.has_audio:
        if not 0 < probe.duration <= 30:
            raise ValueError("Use audio up to 30 seconds for reverse playback.")
        return _video_command_output(
            data,
            filename=effect,
            filter_complex=(
                "[0:a:0]atrim=duration=30,aformat=sample_rates=48000:channel_layouts=stereo,"
                "asetpts=PTS-STARTPTS,asplit[f][b];[b]areverse[r];[f][r]concat=n=2:v=0:a=1[a]"
            ),
            map_arguments=["-map", "[a]"],
            output_extension="mp3",
            media_probe=probe,
        )
    if not probe.has_video:
        raise ValueError("That effect needs a video.")
    if effect == "boomerang":
        if (
            not 0 < probe.duration <= 30
            or probe.width * probe.height * probe.duration > 25_000_000
        ):
            raise ValueError("Use a smaller or shorter clip for reverse playback.")
        graph = "[0:v]split[f][b];[b]reverse[r];[f][r]concat=n=2:v=1:a=0[v]"
        mapping = ["-map", "[v]"]
        if probe.has_audio:
            graph += (
                ";[0:a]asplit[af][ab];[ab]areverse[ar];[af][ar]concat=n=2:v=0:a=1[a]"
            )
            mapping.extend(["-map", "[a]"])
        return _video_command_output(
            data,
            filename=effect,
            filter_complex=graph,
            map_arguments=mapping,
            media_probe=probe,
        )
    if effect == "datamosh":
        chance, repeat = _mosh_settings(options or {})
        if not 0 < probe.duration <= 12:
            raise ValueError("Use a video up to 12 seconds for this animation.")
        try:
            return _datamosh_video(path, probe, chance, repeat)
        except ValueError:
            # Some FFmpeg builds cannot parse an elementary MPEG-4 stream
            # using image2pipe. Preserve the existing optical-flow fallback.
            pass
        frames, _ = _video_frames(path, probe)
        result = _look(frames, effect, chance=chance, repeat=repeat)
        output = path.with_name("datamosh.mp4")
        w, h = result[0].size
        _run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "rawvideo",
                "-pix_fmt",
                "rgba",
                "-s",
                f"{w}x{h}",
                "-r",
                "12",
                "-i",
                "pipe:0",
                "-i",
                str(path),
                "-map",
                "0:v",
                "-map",
                "1:a:0?",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-t",
                str(probe.duration),
                "-movflags",
                "+faststart",
                str(output),
            ],
            input_data=b"".join(im.tobytes() for im in result),
        )
        return EffectResult(output.read_bytes(), output.name)
    filters = {
        "stabilize": "deshake=edge=mirror",
        "vhs": "rgbashift=rh=3:bh=-3,noise=alls=19:allf=t+u,drawgrid=w=0:h=4:t=1:c=black@0.18",
        "crt": "lenscorrection=k1=0.16:k2=0.05,drawgrid=w=0:h=3:t=1:c=black@0.35,vignette",
        "trails": "tmix=frames=7:weights='7 6 5 4 3 2 1'",
        "ghost": "tmix=frames=5:weights='3 0 0 0 2'",
    }
    return _video_command_output(
        data,
        filename=effect,
        video_filter=filters[effect] + ",pad=ceil(iw/2)*2:ceil(ih/2)*2",
        media_probe=probe,
    )


def relative_crop(spec: str) -> tuple[float, float, float, float]:
    """Convert x,y,width,height percentages to normalized edges of the kept area."""
    parts = spec.split(",")
    if len(parts) != 4 or any(
        not re.fullmatch(r"\d{1,3}(?:\.\d{1,6})?%", part.strip()) for part in parts
    ):
        raise ValueError("Use four percentages, e.g. 0%,0%,100%,50%.")
    x, y, width, height = (float(part.strip()[:-1]) for part in parts)
    if not width or not height or x + width > 100 or y + height > 100:
        raise ValueError("The crop must fit inside the frame.")
    return x / 100, y / 100, (x + width) / 100, (y + height) / 100


def crop_box(w: int, h: int, spec: str, ratio: bool) -> tuple[int, int, int, int]:
    if ratio:
        if not re.fullmatch(r"[1-9]\d{0,4}[:/][1-9]\d{0,4}", spec):
            raise ValueError("Provide a ratio such as 16:9.")
        a, b = map(int, re.split("[:/]", spec))
        width = min(w, round(h * a / b))
        height = min(h, round(w * b / a))
        x, y = (w - width) // 2, (h - height) // 2
    elif "%" in spec:
        left, top, right, bottom = relative_crop(spec)
        x, y = round(w * left), round(h * top)
        width, height = round(w * right) - x, round(h * bottom) - y
    else:
        if not re.fullmatch(r"\d{1,5}(?:[, x]+\d{1,5}){3}", spec):
            raise ValueError("Provide x,y,width,height, e.g. 10,20,300,150.")
        x, y, width, height = map(int, re.split("[, x]+", spec))
    if min(width, height) <= 0 or x + width > w or y + height > h:
        raise ValueError(f"Crop must fit inside the {w}×{h} image.")
    return x, y, x + width, y + height


def _stabilize_animation(frames: list[Image.Image], delays: list[int]) -> EffectResult:
    if len(frames) < 2:
        raise ValueError("Provide an animated GIF or a video to stabilize.")
    w, h = frames[0].size
    scale = min(1.0, 320 / max(w, h))
    size = round(w * scale), round(h * scale)
    if min(size) < 8:
        raise ValueError("That animation is too narrow to stabilize.")

    # Estimate translation on small, windowed frames. Ignore scene cuts and
    # weak matches so they don't drag the following frames across the canvas.
    window = cv2.createHanningWindow(size, cv2.CV_32F)
    path = np.zeros((len(frames), 2), dtype=np.float32)
    previous = None
    for i, frame in enumerate(frames):
        gray = np.asarray(frame.convert("L").resize(size), dtype=np.float32)
        current = (gray - gray.mean()) * window
        if previous is not None:
            (dx, dy), confidence = cv2.phaseCorrelate(previous, current)
            path[i] = path[i - 1]
            if confidence > 0.15 and abs(dx) < size[0] / 4 and abs(dy) < size[1] / 4:
                path[i] += (dx * w / size[0], dy * h / size[1])
        previous = current

    # Keep deliberate panning; compensate only the jitter around the local path.
    smooth = cv2.GaussianBlur(path, (1, 13), sigmaX=3)
    for i, (x, y) in enumerate(smooth - path):
        frame = frames[i]
        transform = np.array([[1, 0, x], [0, 1, y]], dtype=np.float32)
        opaque = frame.getchannel("A").getextrema()[0] == 255
        border = cv2.BORDER_REFLECT if opaque else cv2.BORDER_CONSTANT
        frames[i] = Image.fromarray(
            cv2.warpAffine(np.asarray(frame), transform, (w, h), borderMode=border)
        )
    return _save_frames(frames, delays, filename="stabilize")


def _compress(path: Path, probe: MediaProbe, limit: int) -> EffectResult:
    fmt = "mp4" if probe.has_video else "mp3"
    if path.stat().st_size <= limit and (
        (
            fmt == "mp4"
            and "mp4" in probe.format_names
            and probe.can_copy_video_to_discord_mp4
        )
        or (fmt == "mp3" and "mp3" in probe.format_names)
    ):
        return EffectResult(path.read_bytes(), "compressed." + fmt, probe.has_video)
    output = path.with_suffix("." + fmt)
    for attempt in range(2):
        edit = MediaEdit(limit=limit)
        _run(
            edit.arguments(
                str(path), str(output), fmt, probe.duration, probe.has_audio, attempt
            )
        )
        if 0 < output.stat().st_size <= limit:
            return EffectResult(
                output.read_bytes(), "compressed." + fmt, probe.has_video
            )
    raise ValueError("I couldn't fit that size. Try a larger target or shorter clip.")


def _image_compress(
    frames: list[Image.Image], durations: list[int], limit: int
) -> EffectResult:
    for side in (1600, 960, 640, 384, 192, 96):
        scaled = [
            ImageOps.contain(frame, (side, side), Image.Resampling.LANCZOS)
            if max(frame.size) > side
            else frame
            for frame in frames
        ]
        result = _save_frames(
            scaled,
            durations,
            filename="compressed",
            jpeg_quality=82
            if len(frames) == 1 and frames[0].getchannel("A").getextrema() == (255, 255)
            else None,
        )
        if len(result.data) <= limit:
            return result
    raise ValueError("Try a larger target size.")


def _frame(path: Path, probe: MediaProbe, at: float) -> EffectResult:
    if not probe.has_video or (probe.duration and at >= probe.duration):
        raise ValueError("Choose a timestamp inside the video.")
    output = path.with_name("frame.png")
    _run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-ss",
            str(at),
            "-i",
            str(path),
            "-frames:v",
            "1",
            str(output),
        ]
    )
    if not output.exists():
        raise ValueError("No frame found at that time.")
    return EffectResult(output.read_bytes(), output.name)


def _first(data: bytes) -> Image.Image:
    with Image.open(BytesIO(data)) as im:
        if im.width * im.height > 25_000_000:
            raise ValueError("That image is too large.")
        im.thumbnail((768, 768))
        return im.convert("RGBA")


def _typewriter_video(
    data: bytes, probe: MediaProbe, options: dict[str, Any]
) -> EffectResult:
    if not probe.has_video or probe.duration <= 0:
        raise ValueError("Provide an image, GIF or video.")

    # Render only the transparent letters in memory. Keep the clip on its
    # original timeline, with the completed text held until the last frame.
    size = _animation_size(probe)
    background = "[0:v]setpts=PTS-STARTPTS"
    if options.get("size"):
        size = _canvas_size(options["size"])
        dims = f"{size[0]}:{size[1]}"
        background += f",scale={dims}:force_original_aspect_ratio=increase,crop={dims}"
    layer = animate("typewriter", [Image.new("RGBA", size)], [], [], options)
    with Image.open(BytesIO(layer.data)) as letters:
        # Leave time to read the last word even on very short clips.
        interval = probe.duration * 0.8 / max(1, letters.n_frames - 1)
    return _video_command_output(
        data,
        filename="typewriter",
        media_probe=probe,
        second_data=layer.data,
        filter_complex=(
            f"{background}[base];"
            f"[1:v]settb=AVTB,setpts='min(PTS-STARTPTS,N*{interval:g}/TB)'[text];"
            "[text][base]scale2ref=iw:ih:flags=lanczos[ink][clip];"
            "[clip][ink]overlay=eof_action=repeat,pad=ceil(iw/2)*2:ceil(ih/2)*2[v]"
        ),
        map_arguments=["-map", "[v]", "-map", "0:a?"],
    )


@to_thread
def apply(
    data: bytes, effect: str, options: dict[str, Any], others: list[bytes]
) -> EffectResult:
    if effect in {"freeze", "unfreeze", "gifloop"}:
        try:
            plays = {"freeze": 1, "unfreeze": 0}.get(
                effect, int(options.get("plays", 0))
            )
        except ValueError:
            raise ValueError(
                "Provide a whole number of plays or 0 to loop forever."
            ) from None
        if data.startswith(b"GIF"):
            return set_loop(data, plays)
    else:
        plays = None
    if effect == "typewriter" and (
        not data or options.get("transparent") or options.get("background")
    ):
        return animate(effect, [], [], [], options)
    if effect in {"dvd", "slideshow", "morph"}:
        try:
            frames = [_first(data)]
        except OSError:
            raise ValueError("Provide a still image or GIF.") from None
        delays = [100]
    else:
        try:
            frames, delays, _ = _load_image_frames(data)
        except NotPillowMedia:
            frames, delays = [], []
    if not frames:
        with tempfile.TemporaryDirectory(prefix="fishie-edit-") as directory:
            path = Path(directory) / "source.media"
            path.write_bytes(data)
            probe = _probe_path(str(path))
            if effect == "typewriter":
                return _typewriter_video(data, probe, options)
            if effect == "frame":
                return _frame(path, probe, seconds(options["at"]))
            if effect == "compress":
                return _compress(path, probe, options["limit"])
            if effect in {"normalize", "stabilize", "boomerang", "android", *LOOKS}:
                return _video(data, path, probe, effect, options)
            if effect in {"cropratio", "croprectangle"}:
                region = options["region"]
                if effect == "croprectangle" and "%" in region:
                    # Use the decoded dimensions after FFmpeg applies phone rotation.
                    left, top, right, bottom = relative_crop(region)
                    crop = (
                        f"round(iw*{right})-round(iw*{left}):"
                        f"round(ih*{bottom})-round(ih*{top}):"
                        f"round(iw*{left}):round(ih*{top})"
                    )
                else:
                    x, y, r, b = crop_box(
                        probe.width, probe.height, region, effect == "cropratio"
                    )
                    crop = f"{r - x}:{b - y}:{x}:{y}"
                return _video_command_output(
                    data,
                    filename="crop",
                    video_filter=f"crop={crop}:exact=1,pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    media_probe=probe,
                )
            frames, delays = _video_frames(path, probe, archive=effect == "frames")

    if effect == "normalize":
        raise ValueError("This file has no audio to normalize.")
    if effect == "stabilize":
        return _stabilize_animation(frames, delays)
    if effect == "frames":
        return export_frames(frames)
    if effect == "compress":
        return _image_compress(frames, delays, options["limit"])
    if effect == "frame":
        at = options["at"]
        if at.startswith("#") and at[1:].isdigit():
            index = int(at[1:]) - 1
        else:
            remaining = round(1000 * seconds(at))
            index = 0
            while index < len(delays) and remaining >= delays[index]:
                remaining -= delays[index]
                index += 1
        if not 0 <= index < len(frames):
            raise ValueError("Choose a frame or time inside the animation.")
        return _save_frames([frames[index]], [100], filename="frame")
    if plays is not None:
        gif = _save_frames(frames, delays, filename="loop")
        return set_loop(gif.data, plays)
    if effect in {"cropratio", "croprectangle"}:
        box = crop_box(*frames[0].size, options["region"], effect == "cropratio")
        return _save_frames([im.crop(box) for im in frames], delays, filename="crop")
    if effect == "datamosh":
        chance, repeat = _mosh_settings(options)
        return _save_frames(
            _look(frames, effect, chance=chance, repeat=repeat), delays, filename=effect
        )
    if effect in LOOKS:
        return _save_frames(_look(frames, effect), delays, filename=effect)
    try:
        extra = [_first(item) for item in others]
    except OSError:
        raise ValueError("Additional inputs must be images.") from None
    return animate(effect, frames, delays, extra, options)
