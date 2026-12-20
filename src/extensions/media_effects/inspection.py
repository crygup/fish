"""Local media inspection, OCR and speech recognition."""

from __future__ import annotations

import subprocess
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

from utils.ffmpeg import FILE_INPUT
from utils.media_edits import format_file_size
from utils.translate import LANGUAGES

from .runtime import cancellable_to_thread
from .subprocesses import probe_media_json

OCR = {
    "en": "eng",
    "ja": "jpn",
    "vertical": "jpn_vert",
    "ko": "kor",
    "zh-cn": "chi_sim",
    "zh-tw": "chi_tra",
    "es": "spa",
    "fr": "fra",
    "de": "deu",
    "pt": "por",
    "it": "ita",
    "ru": "rus",
    "ar": "ara",
}
# Let Tesseract try the installed horizontal models in one pass. The vertical
# Japanese model needs an explicit layout choice, not a second language guess.
AUTO_OCR = "+".join(model for code, model in OCR.items() if code != "vertical")


def language(value: str, *, target: bool = False) -> str:
    """Resolve language names and flags to translation codes, not OCR models."""
    name = value.strip().lower()
    if name in ("chinese", "zh"):
        name = "zh-cn"
    code = next(
        (k for k, v in LANGUAGES.items() if name in (k.lower(), v.lower())), name
    )
    if target:
        if code not in LANGUAGES:
            raise ValueError(
                "Choose a supported translation language, such as english or fr."
            )
        return code
    if code != "auto" and code not in OCR:
        raise ValueError("OCR languages: auto, " + ", ".join(OCR) + ".")
    return code


def _run(*args: str, timeout: int = 30) -> str:
    try:
        result = subprocess.run(args, capture_output=True, check=True, timeout=timeout)
    except FileNotFoundError:
        raise ValueError("This tool isn't installed on this server yet.") from None
    except subprocess.SubprocessError:
        raise ValueError(
            "I couldn't read that file. Try a smaller image or shorter clip."
        ) from None
    return result.stdout.decode("utf8", "replace").strip()


def _summarize(path: Path) -> str:
    media = probe_media_json(
        str(path),
        show_entries="format=format_name,duration,bit_rate:stream=codec_type,codec_name,width,height,avg_frame_rate,channels,sample_rate",
        check=False,
    )
    info = media.get("format", {})
    streams = media.get("streams", [])
    if not streams:
        raise ValueError("I couldn't identify that media.")
    formats = info.get("format_name", "unknown").removesuffix("_pipe").split(",")
    rows = [
        f"Format: {' / '.join(formats).upper()}",
        f"Size: {format_file_size(path.stat().st_size)}",
    ]
    if info.get("duration"):
        rows.append(f"Duration: {float(info['duration']):.2f}s")
    if info.get("bit_rate"):
        rows.append(f"Bitrate: {int(info['bit_rate']) / 1000:,.0f} kbps")
    for s in streams[:10]:
        codec = s.get("codec_name", "unknown")
        if s.get("codec_type") == "video":
            row = f"Visual: {codec} · {s.get('width')}×{s.get('height')}"
            if s.get("avg_frame_rate") not in (None, "0/0", "0/1") and info.get(
                "duration"
            ):
                row += f" · {float(Fraction(s['avg_frame_rate'])):.2f} fps"
            rows.append(row)
        elif s.get("codec_type") == "audio":
            rows.append(
                f"Audio: {codec} · {s.get('sample_rate', '?')} Hz · {s.get('channels', '?')} ch"
            )
    return "\n".join(rows)


@cancellable_to_thread
def inspect_media(
    data: bytes, action: str, *, lang: str = "auto", srt: bool = False
) -> str:
    with TemporaryDirectory(prefix="fishie-read-") as directory:
        path = Path(directory) / "input"
        path.write_bytes(data)
        if action == "mediainfo":
            return _summarize(path)
        ffmpeg = (
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            *FILE_INPUT,
            "-i",
            str(path),
        )
        if action == "transcribe":
            wav = path.with_suffix(".wav")
            _run(
                *ffmpeg,
                "-vn",
                "-t",
                "301",
                "-ac",
                "1",
                "-ar",
                "16000",
                "-c:a",
                "pcm_s16le",
                str(wav),
            )
            if wav.stat().st_size > 300 * 32000 + 1024:
                raise ValueError(
                    "Transcription supports up to five minutes. Trim the clip first."
                )
            fmt = "srt" if srt else "txt"
            _run(
                "whisper-cli",
                "-np",
                "-m",
                "/opt/fishie/whisper-base.bin",
                "-l",
                "auto",
                "-t",
                "2",
                "-f",
                str(wav),
                "-o" + fmt,
                "-of",
                str(path),
                timeout=180,
            )
            output = path.with_suffix("." + fmt)
            text = output.read_text(encoding="utf-8").strip() if output.exists() else ""
            if not text:
                raise ValueError("I couldn't detect speech in that clip.")
            return text
        picture = path.with_suffix(".png")
        _run(
            *ffmpeg,
            "-frames:v",
            "1",
            "-vf",
            "scale=w='min(2400,iw)':h='min(2400,ih)':force_original_aspect_ratio=decrease",
            str(picture),
        )
        if lang == "auto":
            models = AUTO_OCR if action == "ocrtranslate" else "eng+jpn"
        else:
            models = OCR[lang]
        text = _run("tesseract", str(picture), "stdout", "-l", models)
        if not text:
            raise ValueError(
                "I couldn't find readable text. Try a clearer image or specify -lang."
            )
        return text
