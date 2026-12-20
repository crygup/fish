from __future__ import annotations

import asyncio
import math
import random as random_module
import re
import shlex
import time
from collections.abc import Awaitable, Mapping
from functools import lru_cache, wraps
from io import BytesIO
from typing import TYPE_CHECKING, Any, Callable, Literal, Optional, Sequence, cast
from urllib.parse import urlsplit

import discord
import emoji as emoji_lib
import numpy as np
import pycountry
from discord import MediaGalleryItem, app_commands, ui
from discord.ext import commands
from PIL import (
    Image,
    ImageChops,
    ImageDraw,
    ImageFont,
    ImageOps,
    UnidentifiedImageError,
)

from core import Cog
from utils import (
    TEMP_MEDIA_MAX_BYTES,
    MediaConverter,
    SimplePages,
    fetch_public_bytes,
)
from utils.converters import TwemojiConverter
from utils.downloads import Downloader, is_downloadable_media_page
from utils.errors import DownloadError
from utils.hosted_media import compression_limit, upload_limit
from utils.media_sites import media_site
from utils.network import refresh_discord_attachment_url
from utils.recognition import still_frame
from utils.rich_text import (
    draw_inline_tokens,
    inline_animation_duration,
    measure_inline_tokens,
    resolve_inline_images,
    text_font,
    wrap_inline_text,
)
from utils.translate import translate
from utils.unit_conversion import (
    ConversionError,
    convert_request,
    parse_conversion_expression,
)

from . import editing, emojify, inspection, studio
from .audio_effects import (
    AudioEffect,
    audio_effect_catalog,
    audio_effect_data,
    find_audio_effect,
)
from .delivery import send_effect_result, send_effect_results
from .image_assets import ImageAsset, image_asset_catalog
from .palette import PaletteView
from .processing import (
    CHAINABLE_STILLS,
    MAX_MEDIA_DURATION,
    PRIDE_FLAGS,
    EffectResult,
    MediaProbe,
    NotPillowMedia,
    compress_media_to_size,
    convert_media,
    encode_still,
    fish_native,
    make_flag_asset,
    probe_media,
    render_average_colors,
    render_combine_effect,
    render_image_effect,
    render_overlay_effect,
    render_sound_effect_batch,
    render_still_step,
    render_text_effect,
    render_video_effect,
)
from .runtime import cancellable_to_thread as to_thread
from .subprocesses import probe_media_json, run_media_command
from .video_assets import VideoAsset, video_asset_catalog

if TYPE_CHECKING:
    from core.bot import Fishie
    from extensions.context import Context

Image.MAX_IMAGE_PIXELS = 25_000_000

MEDIA_INPUT_DESCRIPTION = "User/Emoji/Media URL"
MEDIA_EFFECT_TIMEOUT = 60
MEDIA_OUTPUT_FORMATS = frozenset(
    {"mp4", "mov", "webm", "gif", "mp3", "wav", "ogg", "opus"}
)
RANDOM_EFFECTS = (
    "blur",
    "brightness",
    "contrast",
    "deepfry",
    "distort",
    "exposure",
    "fadein",
    "fadeout",
    "falsecolor",
    "fisheye",
    "flip",
    "glitch",
    "grain",
    "grayscale",
    "huerotate",
    "implode",
    "invert",
    "lag",
    "legoify",
    "magik",
    "gifmagik",
    "mirror",
    "noise",
    "oilpaint",
    "parallax",
    "pixelate",
    "resize",
    "rotate",
    "saturation",
    "sepia",
    "sharpen",
    "shuffle",
    "slidein",
    "slideout",
    "swirl",
    "gifswirl",
    "tint",
    "vignette",
    "watercolor",
    "explode",
    "bounce",
    "crop",
    "removebars",
    "removecaption",
    "zoom",
)
RANDOM_AUDIO_EFFECTS = (
    "audiocompress",
    "audiodeepvoice",
    "audiodestroy",
    "audioecho",
    "audionightcore",
    "audiopitch",
    "audioreverb",
    "audioreverse",
    "audiosurround",
    "audiounderwater",
    "bassboost",
    "basslower",
    "reverse",
    "soundeffect",
    "speed",
    "volume",
)
RANDOM_VIDEO_EFFECTS = ("adhd", "reverse", "speed")
RANDOM_OVERLAY_EFFECTS = ("overlayflag", "overlay")
RANDOM_OVERLAY_SOURCE_KINDS = ("emoji", "user", "image", "video", "media", "flag")
OVERLAY_SOURCE_KIND_ALIASES = {
    "emoji": "emoji",
    "emojis": "emoji",
    "user": "user",
    "users": "user",
    # ``asset`` remains a parser-only compatibility alias. Public help uses
    # the clearer ``image`` name for bundled image overlays.
    "asset": "image",
    "assets": "image",
    "image": "image",
    "images": "image",
    "video": "video",
    "videos": "video",
    "media": "media",
    "flag": "flag",
    "flags": "flag",
}
OVERLAY_RANDOM_WORDS = frozenset({"random", "rand"})
RANDOM_OVERLAY_POSITIONS = (
    "top-left",
    "top",
    "top-right",
    "left",
    "center",
    "right",
    "bottom-left",
    "bottom",
    "bottom-right",
)
PIPELINE_DISALLOWED_EFFECTS = frozenset({"enlarge"})
ANIMATED_DISTORTION_EFFECTS = frozenset({"magik", "swirl", "gifmagik", "gifswirl"})
RANDOM_POSITIONAL_NUMBERS = {
    "at",
    "duration",
    "source_start",
    "source_stop",
    "start",
    "stop",
    "x",
    "y",
}
SPIN3D_SIZE = 512
SPIN3D_FRAMES = 37
SPIN3D_FRAME_DURATION = 20
SPIN3D_ANIMATED_SIZE = 384
SPIN3D_MAX_ANIMATION_DURATION = 10_000
SPIN3D_MAX_ANIMATION_FRAMES = 150
SPIN3D_MAX_DECODED_PIXELS = 150_000_000
GLOBE_SIZE = 384
GLOBE_ANIMATED_SIZE = 320
GLOBE_TEXTURE_SIZE = 512
SPIN3D_VALUE_FLAG_RE = re.compile(
    r"(?<!\S)--?(?P<name>tilt|t|zoom|z|speed|s)"
    r"(?:\s*=\s*|\s+)"
    r"(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+))(?=\s|$)",
    re.IGNORECASE,
)
SPIN3D_CLOCKWISE_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:clockwise|c)(?=\s|$)",
    re.IGNORECASE,
)
SPIN3D_UNSET_VALUE_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:tilt|t|zoom|z|speed|s)(?=\s|$)",
    re.IGNORECASE,
)


def _parse_overlay_selector(value: str) -> tuple[str, str | None] | None:
    """Parse an overlay source kind and optional name.

    The text overlay command accepts both the legacy ``random emoji`` form and
    the more descriptive ``emoji random``/``user name`` forms. A ``None``
    selector means that the kind should be chosen randomly.
    """
    try:
        tokens = shlex.split(value)
    except ValueError as error:
        raise commands.BadArgument(
            "The random overlay arguments contain an unmatched quote."
        ) from error
    if not tokens:
        return None
    first = tokens[0].casefold()
    if first in OVERLAY_RANDOM_WORDS:
        if len(tokens) == 1:
            return "all", None
        kind = OVERLAY_SOURCE_KIND_ALIASES.get(tokens[1].casefold())
        if kind is None:
            raise commands.BadArgument(
                "Random overlay must be emoji, user, image, video, media, or flag."
            )
        selector = " ".join(tokens[2:]).strip() or None
    else:
        kind = OVERLAY_SOURCE_KIND_ALIASES.get(first)
        if kind is None:
            return None
        selector = " ".join(tokens[1:]).strip() or None

    # ``image`` is the public name for the bundled image pool and should not
    # require an image literally named "image".
    if kind == "image" and selector is not None:
        normalized = selector.casefold()
        if normalized in OVERLAY_RANDOM_WORDS or normalized in {
            "image",
            "images",
            "asset",
            "assets",
        }:
            selector = None
    elif kind == "video" and selector is not None:
        if selector.casefold() in OVERLAY_RANDOM_WORDS | {"video", "videos"}:
            selector = None
    elif selector is not None and selector.casefold() in OVERLAY_RANDOM_WORDS:
        selector = None
    return kind, selector


def _random_overlay_kind(value: str) -> str | None:
    """Return an overlay source kind, or ``None`` for normal media."""
    parsed = _parse_overlay_selector(value)
    return parsed[0] if parsed is not None else None


def _looks_like_url(value: str) -> bool:
    parsed = urlsplit(value.strip())
    return parsed.scheme.casefold() in {"http", "https"} and bool(parsed.netloc)


def _random_overlay_label(value: object) -> str:
    """Return a readable name for a randomly selected emoji source."""
    name = getattr(value, "name", None)
    if isinstance(name, str) and name.strip():
        return name.strip()

    text = str(value).strip()
    custom = re.fullmatch(r"<a?:(?P<name>[^:>]+):\d+>", text)
    if custom is not None:
        return custom.group("name")
    if text and not text.startswith(("http://", "https://")):
        demojized = emoji_lib.demojize(text)
        if demojized != text:
            return demojized.strip(":").replace("_", " ")
    return text


def _random_overlay_display(label: str) -> str:
    source_kind, separator, source_name = label.partition(": ")
    if separator:
        return f"overlay {source_kind} {source_name.casefold()}"
    return f"overlay image {label.casefold()}"


def _random_overlay_note(label: str) -> str:
    return f"Applied: {_random_overlay_display(label)}"


@lru_cache(maxsize=1)
def _unicode_overlay_emojis() -> tuple[str, ...]:
    return tuple(
        value
        for value in emoji_lib.EMOJI_DATA
        if TwemojiConverter.is_unicode_emoji(value)
    )


GLOBE_SPEED_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:speed|s)"
    r"(?:\s*=\s*|\s+)"
    r"(?P<value>[+-]?(?:\d+(?:\.\d*)?|\.\d+))(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_AXIS_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:axis|a)(?:\s*=\s*|\s+)(?P<value>\S+)(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_ROTATION_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:rotation|rotate|r)" r"(?:\s*=\s*|\s+)(?P<value>\S+)(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_CLOCKWISE_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:clockwise|c)(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_UNSET_SPEED_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:speed|s)(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_UNSET_AXIS_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:axis|a)(?=\s|$)",
    re.IGNORECASE,
)
GLOBE_UNSET_ROTATION_FLAG_RE = re.compile(
    r"(?<!\S)--?(?:rotation|rotate|r)(?=\s|$)",
    re.IGNORECASE,
)
RESIZE_DIMENSIONS_RE = re.compile(r"^(?P<width>\d{1,4})[xX×](?P<height>\d{1,4})$")


def media_effect_timeout(callback: Any) -> Any:
    """Limit a complete media-effect command, including downloads, to 60 seconds."""

    @wraps(callback)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        try:
            async with asyncio.timeout(MEDIA_EFFECT_TIMEOUT):
                return await callback(*args, **kwargs)
        except TimeoutError as error:
            raise commands.BadArgument(
                "That effect took longer than 60 seconds. Try a shorter or smaller file."
            ) from error

    return wrapped


class _RunProgress:
    """Post one unobtrusive progress message only when a run exceeds a minute."""

    def __init__(self, ctx: Context, total: int):
        self.ctx = ctx
        self.total = total
        self.step = 0
        self.label = "downloading media"
        self.changed = asyncio.Event()
        self.done = asyncio.Event()
        self.owner = asyncio.current_task()
        self.task = asyncio.create_task(self._report())
        self.task.add_done_callback(self._consume_result)
        if self.owner is not None:
            self.owner.add_done_callback(lambda _task: self.close())

    @staticmethod
    def _consume_result(task: asyncio.Task[Any]) -> None:
        if not task.cancelled():
            task.exception()

    def update(self, step: int, label: str) -> None:
        self.step = step
        self.label = label
        self.changed.set()

    def close(self) -> None:
        self.done.set()
        self.changed.set()

    def _content(self) -> str:
        if self.step:
            return (
                f"Still working... Step **{self.step}/{self.total}**: **{self.label}**"
            )
        return f"Still working... Preparing **{self.total}** expanded effect steps."

    async def _report(self) -> None:
        try:
            await asyncio.wait_for(self.done.wait(), timeout=60)
            return
        except TimeoutError:
            pass
        if self.owner is not None and self.owner.done():
            return

        interaction = getattr(self.ctx, "interaction", None)
        if interaction is not None:
            try:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                message = await interaction.edit_original_response(
                    content=self._content()
                )
                self.ctx._previous_message = message
            except Exception:
                return

            last_content = self._content()
            while not self.done.is_set() and not (
                self.owner is not None and self.owner.done()
            ):
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=10)
                except TimeoutError:
                    pass
                if self.done.is_set():
                    break
                content = self._content()
                if content == last_content:
                    continue
                try:
                    message = await interaction.edit_original_response(content=content)
                    self.ctx._previous_message = message
                except Exception:
                    break
                last_content = content
            return

        try:
            message = await self.ctx.send_new(self._content())
        except Exception:
            return
        last_content = self._content()
        try:
            while not self.done.is_set() and not (
                self.owner is not None and self.owner.done()
            ):
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), timeout=10)
                except TimeoutError:
                    pass
                if self.done.is_set():
                    break
                content = self._content()
                if content != last_content:
                    try:
                        await message.edit(content=content)
                    except Exception:
                        break
                    last_content = content
        finally:
            try:
                await message.delete()
            except Exception:
                pass


def _random_effect_choices(count: int) -> list[str]:
    available = tuple(
        effect for effect in RANDOM_EFFECTS if effect not in PIPELINE_DISALLOWED_EFFECTS
    )
    if count > len(available):
        raise commands.BadArgument(
            f"A pipeline can contain up to {len(available)} unique random effects."
        )
    return random_module.SystemRandom().sample(available, count)


def _randomize_overlay_options(
    options: dict[str, Any],
    rng: random_module.Random | random_module.SystemRandom,
) -> None:
    """Choose a bounded overlay size and an in-canvas anchor position."""
    options["scale"] = round(rng.uniform(0.1, 1.0), 2)
    options.pop("size", None)
    options["position"] = rng.choice(RANDOM_OVERLAY_POSITIONS)
    # Named positions plus a scale no larger than the base keep every edge
    # inside the background. Random offsets would defeat that guarantee.
    options["x"] = 0
    options["y"] = 0
    options["stretch"] = False


def _randomize_effect_timing(
    effect: str,
    options: dict[str, Any],
    media_duration: float,
    rng: random_module.Random | random_module.SystemRandom,
) -> None:
    """Choose a valid partial-media window for a randomly selected effect."""
    bounds = EFFECT_NUMERIC_BOUNDS.get(effect, {})
    if "start" not in bounds or "stop" not in bounds or media_duration <= 0:
        return

    upper = min(media_duration, bounds["start"][1], bounds["stop"][1])
    if upper <= 0:
        return

    minimum_window = min(upper, max(0.05, upper * 0.1))
    start = round(rng.uniform(0, max(0.0, upper - minimum_window)), 3)
    options["start"] = start
    options.pop("duration", None)
    # Half of randomized effects continue to the end of the media. Omitting
    # stop is different from explicitly passing zero to timed renderers.
    if rng.random() < 0.5:
        options.pop("stop", None)
        return
    stop_minimum = min(upper, start + minimum_window)
    stop = rng.uniform(stop_minimum, upper) if stop_minimum < upper else upper
    options["stop"] = round(max(start + 0.001, stop), 3)


def _image_animation_state(data: bytes) -> tuple[bool, bool]:
    """Return ``(is_image, is_animated)`` without decoding every frame."""
    try:
        with Image.open(BytesIO(data)) as opened:
            frame_count = int(getattr(opened, "n_frames", 1))
            return True, frame_count > 1
    except (UnidentifiedImageError, OSError):
        return False, False


def _resolve_pipeline_random_effects(
    effects: list[tuple[str, dict[str, Any]]],
    *,
    allow_audio: bool = False,
    allow_visual: bool = True,
    media_duration: float = 0.0,
    media_animated: bool = False,
    media_is_video: bool = False,
) -> list[tuple[str, str, dict[str, Any]]]:
    rng = random_module.SystemRandom()
    resolved: list[tuple[str, str, dict[str, Any]]] = []
    for effect, options in effects:
        if effect == "random":
            category = str(options.get("category", "all")).casefold()
            if category not in {"all", "visual", "audio", "overlay", "generator"}:
                raise commands.BadArgument(
                    "Choose all, visual, audio, overlay or generator."
                )
            if category == "generator":
                pool = tuple(sorted(studio.GENERATORS - {"wordcloud"}))
            elif category == "audio":
                if not allow_audio:
                    raise commands.BadArgument(
                        "Random audio needs media with an audio track."
                    )
                pool = RANDOM_AUDIO_EFFECTS
            elif category == "overlay":
                if not allow_visual:
                    raise commands.BadArgument(
                        "Random overlay needs media with a video or image track."
                    )
                pool = RANDOM_OVERLAY_EFFECTS
            elif category == "visual":
                if not allow_visual:
                    raise commands.BadArgument(
                        "Random visual needs media with a video or image track."
                    )
                pool = RANDOM_EFFECTS + (RANDOM_VIDEO_EFFECTS if media_is_video else ())
            else:
                if allow_visual and allow_audio:
                    pool = (
                        *RANDOM_EFFECTS,
                        *(RANDOM_VIDEO_EFFECTS if media_is_video else ()),
                        *RANDOM_AUDIO_EFFECTS,
                    )
                elif allow_visual:
                    pool = RANDOM_EFFECTS + (
                        RANDOM_VIDEO_EFFECTS if media_is_video else ()
                    )
                elif allow_audio:
                    pool = RANDOM_AUDIO_EFFECTS
                else:
                    raise commands.BadArgument(
                        "No random effects are compatible with that media."
                    )
            # A visual effect can appear in both the general and video-only
            # pools.  Keep one entry per effect so ``random`` does not make a
            # compatible effect more likely merely because it was registered
            # in two categories.
            pool = tuple(
                dict.fromkeys(
                    effect
                    for effect in pool
                    if effect not in PIPELINE_DISALLOWED_EFFECTS
                )
            )
            if media_animated or media_is_video:
                pool = tuple(
                    effect
                    for effect in pool
                    if effect not in ANIMATED_DISTORTION_EFFECTS
                )
            if (
                options.get("fullrandom")
                and allow_visual
                and category in {"all", "visual"}
            ):
                if not media_is_video:
                    pool += ("dvd", "typewriter", "averagecolors")
                if media_animated or (media_is_video and 0 < media_duration <= 12):
                    pool += ("stabilize",)
                if not media_is_video or 0 < media_duration <= 12:
                    pool = tuple(dict.fromkeys((*pool, *studio.RANDOM_VISUAL)))
                    if media_animated or media_is_video:
                        pool += ("datamosh",)
            if (
                category == "overlay"
                and options.get("fullrandom")
                and (not media_is_video or 0 < media_duration <= 12)
            ):
                pool += studio.OVERLAYS
            if (
                options.get("fullrandom")
                and allow_audio
                and not allow_visual
                and 0 < media_duration <= 30
            ):
                pool += ("boomerang", "android")
            if not pool:
                raise commands.BadArgument(
                    "No random effects are available for that category."
                )
            chosen = rng.choice(pool)
            if (chosen in studio.SPECS or chosen == "datamosh") and (
                options.get("fullrandom") or category == "generator"
            ):
                overrides = {
                    k: v
                    for k, v in options.items()
                    if k in {"start", "stop", "norandom", "fullrandom"}
                }
                resolved.append((chosen, f"random ({chosen})", overrides))
                continue
            chosen_options = {
                name: default
                for name, (_, _, default) in PIPELINE_EFFECTS[chosen][1].items()
            }
            no_random = bool(options.get("norandom"))
            full_random = bool(options.get("fullrandom"))
            if full_random and chosen in {"dvd", "typewriter", "averagecolors"}:
                # The renderer knows the available images and canvas dimensions.
                resolved.append((chosen, f"random ({chosen})", {"fullrandom": True}))
                continue
            if chosen == "soundeffect":
                chosen_options.update(
                    {
                        "effect": "random",
                        "at": 0.0,
                        "random_time": not no_random,
                        "pitch": 0.0,
                        "speed": 1.0,
                        "volume": 1.0,
                    }
                )
                if full_random:
                    chosen_options["random_time"] = True
                    chosen_options["pitch"] = round(rng.uniform(-12, 12), 2)
                    chosen_options["speed"] = round(rng.uniform(0.5, 2), 2)
                label_category = "" if category == "all" else f" {category}"
                resolved.append(
                    (chosen, f"random{label_category} ({chosen})", chosen_options)
                )
                continue
            if not no_random:
                for name, bounds in EFFECT_NUMERIC_BOUNDS.get(chosen, {}).items():
                    if name in RANDOM_POSITIONAL_NUMBERS:
                        continue
                    minimum, maximum, integer = bounds
                    # Keep normal random pixelation readable. Explicit sizes
                    # and fully randomized settings retain the complete range.
                    if chosen == "pixelate" and name == "size" and not full_random:
                        maximum = min(maximum, 24)
                    value: float | int
                    if integer:
                        value = rng.randint(int(minimum), int(maximum))
                    else:
                        value = rng.uniform(minimum, maximum)
                        value = round(value, 2)
                    chosen_options[name] = value
            if full_random:
                for name, choices_for_option in EFFECT_CATEGORICAL_CHOICES.get(
                    chosen, {}
                ).items():
                    chosen_options[name] = rng.choice(choices_for_option)
                for name in PIPELINE_EFFECTS[chosen][2]:
                    chosen_options[name] = bool(rng.getrandbits(1))
                if chosen in {"audiooverlay", "soundeffect"}:
                    chosen_options["source_stop"] = 0.0
                if chosen == "overlay":
                    chosen_options["overlay"] = "random"
            if chosen in {"overlay", "overlayflag"} and (full_random or not no_random):
                _randomize_overlay_options(chosen_options, rng)
            explicit_timing = {
                name: options[name]
                for name in ("start", "stop", "duration")
                if name in options
            }
            if explicit_timing:
                chosen_options.update(explicit_timing)
            elif not no_random:
                _randomize_effect_timing(
                    chosen,
                    chosen_options,
                    media_duration,
                    rng,
                )
            selected_flag: str | None = None
            if category == "overlay":
                if chosen == "overlayflag":
                    selected_flag = rng.choice(
                        EFFECT_CATEGORICAL_CHOICES["overlayflag"]["flag"]
                    )
                    chosen_options["flag"] = selected_flag
                elif chosen == "overlay":
                    chosen_options["overlay"] = "random"
            label_category = "" if category == "all" else f" {category}"
            if (
                chosen == "overlayflag"
                and category == "overlay"
                and selected_flag is not None
            ):
                label = f"random{label_category} (overlayflag: {selected_flag})"
            else:
                label = f"random{label_category} ({chosen})"
            resolved.append((chosen, label, chosen_options))
        else:
            resolved.append((effect, effect, options))
    return resolved


CAPTION_GIF_FILTER = (
    "fps=10,scale=480:-1:flags=lanczos,"
    "split[s0][s1];"
    "[s0]palettegen=max_colors=128:stats_mode=diff[p];"
    "[s1][p]paletteuse=dither=bayer:bayer_scale=5"
)


def _is_klipy_media_url(url: str) -> bool:
    hostname = (urlsplit(url).hostname or "").lower().rstrip(".")
    return hostname in {"klipy.com", "www.klipy.com", "static.klipy.com"}


def _source_prefers_gif(url: str) -> bool:
    """Return whether a source should retain GIF output after an effect.

    Klipy pages are resolved to MP4 for reliable decoding, while Tenor and
    ordinary ``.gif`` URLs can occasionally take the video fallback when a
    GIF has unusual frame metadata.  In all of those cases the user supplied
    an animated image, so the final result should be encoded as a GIF.
    """

    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if _is_klipy_media_url(url) or (
        media_site(url) == "giphy"
        and not parsed.path.startswith("/clips/")
        and not parsed.path.lower().endswith(".mp4")
    ):
        return True
    if hostname in {
        "tenor.com",
        "www.tenor.com",
        "tenor.co",
        "media.tenor.com",
        "media1.tenor.com",
        "c.tenor.com",
    }:
        return True
    return parsed.path.casefold().endswith(".gif")


async def _finalize_pipeline_result(
    result: EffectResult,
    media_url: str,
) -> EffectResult:
    """Keep the original GIF format unless an effect added audio."""
    if not _source_prefers_gif(media_url) or result.filename.casefold().endswith(
        ".gif"
    ):
        return result
    extension = result.filename.rsplit(".", 1)[-1].casefold()
    if extension in {"mp4", "mov", "webm"}:
        if (await probe_media(result.data)).has_audio:
            return result
    elif extension not in {"png", "jpg", "jpeg", "webp", "avif", "bmp", "apng"}:
        return result
    converted = await convert_media(result.data, "gif", 1)
    filename = f"{result.filename.rsplit('.', 1)[0]}.gif"
    return EffectResult(converted.data, filename, converted.displayable)


def _parse_spin3d_input(argument: str) -> tuple[str, float, float, float, bool]:
    tilt = 15.0
    zoom = 1.5
    speed = 1.0

    for match in SPIN3D_VALUE_FLAG_RE.finditer(argument):
        name = match.group("name").lower()
        value = float(match.group("value"))
        if name in {"tilt", "t"}:
            tilt = value
        elif name in {"zoom", "z"}:
            zoom = value
        else:
            speed = value

    media = SPIN3D_VALUE_FLAG_RE.sub(" ", argument)
    clockwise = bool(SPIN3D_CLOCKWISE_FLAG_RE.search(media))
    media = SPIN3D_CLOCKWISE_FLAG_RE.sub(" ", media)
    if SPIN3D_UNSET_VALUE_FLAG_RE.search(media):
        raise ValueError("The tilt, zoom, and speed flags require a number.")

    return " ".join(media.split()), tilt, zoom, speed, clockwise


def _parse_globe_input(argument: str) -> tuple[str, float, str, float, bool]:
    speed = 1.0
    axis = "y"
    rotation = 0.0
    speed_match = GLOBE_SPEED_FLAG_RE.search(argument)
    if speed_match is not None:
        speed = float(speed_match.group("value"))

    axis_match = GLOBE_AXIS_FLAG_RE.search(argument)
    if axis_match is not None:
        axis = axis_match.group("value").casefold()
        if axis not in {"x", "y", "z"}:
            raise ValueError("The axis flag must be x, y, or z.")

    rotation_match = GLOBE_ROTATION_FLAG_RE.search(argument)
    if rotation_match is not None:
        try:
            rotation = float(rotation_match.group("value"))
        except ValueError as error:
            raise ValueError(
                "The rotation flag requires a number of degrees."
            ) from error

    media = GLOBE_SPEED_FLAG_RE.sub(" ", argument)
    media = GLOBE_AXIS_FLAG_RE.sub(" ", media)
    media = GLOBE_ROTATION_FLAG_RE.sub(" ", media)
    clockwise = bool(GLOBE_CLOCKWISE_FLAG_RE.search(media))
    media = GLOBE_CLOCKWISE_FLAG_RE.sub(" ", media)
    if GLOBE_UNSET_SPEED_FLAG_RE.search(media):
        raise ValueError("The speed flag requires a number.")
    if GLOBE_UNSET_AXIS_FLAG_RE.search(media):
        raise ValueError("The axis flag requires x, y, or z.")
    if GLOBE_UNSET_ROTATION_FLAG_RE.search(media):
        raise ValueError("The rotation flag requires a number of degrees.")
    return " ".join(media.split()), speed, axis, rotation, clockwise


def _spin3d_timing(speed: float) -> tuple[int, int]:
    target_duration = SPIN3D_FRAMES * SPIN3D_FRAME_DURATION / speed
    frame_count = max(12, min(74, round(SPIN3D_FRAMES / speed)))
    frame_duration = max(10, round(target_duration / frame_count / 10) * 10)
    return frame_count, frame_duration


def _spin3d_animation_timing(total_duration: int) -> tuple[list[int], list[int]]:
    minimum_interval = 20 if total_duration <= 200 else 40
    capped_interval = math.ceil(total_duration / SPIN3D_MAX_ANIMATION_FRAMES / 10) * 10
    interval = max(minimum_interval, capped_interval)
    timestamps = list(range(0, total_duration, interval))
    durations = [
        max(10, min(interval, total_duration - timestamp)) for timestamp in timestamps
    ]
    return timestamps, durations


def _spin3d_animation_rotations(total_duration: int, speed: float) -> int:
    normal_rotation_duration = SPIN3D_FRAMES * SPIN3D_FRAME_DURATION
    requested_rotations = total_duration * speed / normal_rotation_duration
    return max(1, round(requested_rotations))


def _spin3d_source_timeline(opened: Image.Image) -> tuple[list[int], int]:
    frame_starts: list[int] = []
    total_duration = 0
    decoded_pixels = 0
    frame_pixels = opened.width * opened.height
    frame_total = getattr(opened, "n_frames", 1)

    for frame_index in range(frame_total):
        decoded_pixels += frame_pixels
        if decoded_pixels > SPIN3D_MAX_DECODED_PIXELS:
            raise ValueError("That GIF has too many frames or is too large.")

        opened.seek(frame_index)
        duration = max(20, int(opened.info.get("duration") or 100))
        remaining = SPIN3D_MAX_ANIMATION_DURATION - total_duration
        if remaining <= 0:
            break

        frame_starts.append(total_duration)
        total_duration += min(duration, remaining)

    opened.seek(0)
    return frame_starts, total_duration


def _perspective_coefficients(
    destination: list[tuple[float, float]],
    source: list[tuple[float, float]],
) -> tuple[float, ...]:
    matrix: list[list[float]] = []
    values: list[float] = []
    for (x, y), (u, v) in zip(destination, source):
        matrix.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        values.append(u)
        matrix.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.append(v)
    try:
        coefficients = np.linalg.solve(
            np.asarray(matrix, dtype=float),
            np.asarray(values, dtype=float),
        )
    except np.linalg.LinAlgError as error:
        raise ValueError("That tilt produced an invalid perspective.") from error
    return tuple(float(value) for value in coefficients)


def _spin3d_frame(
    source: Image.Image,
    angle_degrees: float,
    tilt_degrees: float,
    zoom: float,
) -> Image.Image:
    size = source.width
    center = size / 2
    angle = math.radians(angle_degrees)
    tilt = math.radians(tilt_degrees)
    cosine_tilt = math.cos(tilt)
    if abs(cosine_tilt) < 1e-4:
        cosine_tilt = math.copysign(1e-4, cosine_tilt or 1)
    sine_tilt = math.sin(tilt)

    camera_distance = 4.0
    zoom_scale = 2 ** ((zoom - 1.5) / 2.5)
    radius = center * 0.93 * zoom_scale
    destination: list[tuple[float, float]] = []
    for x, y in ((-1, -1), (1, -1), (1, 1), (-1, 1)):
        tilted_y = y * cosine_tilt
        tilted_z = y * sine_tilt
        rotated_x = x * math.cos(angle) + tilted_z * math.sin(angle)
        rotated_z = -x * math.sin(angle) + tilted_z * math.cos(angle)
        perspective = camera_distance / (camera_distance - rotated_z)
        destination.append(
            (
                center + rotated_x * radius * perspective,
                center + tilted_y * radius * perspective,
            )
        )

    source_corners = [
        (0.0, 0.0),
        (float(size), 0.0),
        (float(size), float(size)),
        (0.0, float(size)),
    ]
    coefficients = _perspective_coefficients(destination, source_corners)
    frame = source.transform(
        (size, size),
        Image.Transform.PERSPECTIVE,
        coefficients,
        Image.Resampling.BICUBIC,
        fillcolor=(0, 0, 0, 0),
    )
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).polygon(destination, fill=255)
    frame.putalpha(ImageChops.multiply(frame.getchannel("A"), mask))
    return frame


def _encode_spin3d(
    frames: list[Image.Image],
    frame_duration: int | list[int] = SPIN3D_FRAME_DURATION,
) -> BytesIO:
    output = BytesIO()
    frames[0].save(
        output,
        format="GIF",
        save_all=True,
        append_images=frames[1:],
        duration=frame_duration,
        loop=0,
        disposal=2,
        optimize=False,
    )
    output.seek(0)
    return output


def _prepare_spin3d_source(
    image: Image.Image,
    size: int = SPIN3D_SIZE,
) -> Image.Image:
    image = ImageOps.contain(
        image,
        (size, size),
        Image.Resampling.LANCZOS,
    )
    source = Image.new(
        "RGBA",
        (size, size),
        (0, 0, 0, 0),
    )
    source.alpha_composite(
        image,
        (
            (size - image.width) // 2,
            (size - image.height) // 2,
        ),
    )
    return source


def _prepare_globe_texture(image: Image.Image) -> Image.Image:
    return image.convert("RGBA").resize(
        (GLOBE_TEXTURE_SIZE, GLOBE_TEXTURE_SIZE),
        Image.Resampling.LANCZOS,
    )


@lru_cache(maxsize=4)
def _globe_projection(
    size: int,
) -> tuple[
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
]:
    radius = size * 0.46
    coordinates = (np.arange(size, dtype=np.float32) + 0.5 - size / 2) / radius
    x, y = np.meshgrid(coordinates, coordinates)
    radius_squared = x * x + y * y
    mask = radius_squared <= 1
    z = np.sqrt(np.clip(1 - radius_squared, 0, 1))
    light_x, light_y, light_z = -0.35, -0.3, 0.89
    light_length = math.sqrt(light_x**2 + light_y**2 + light_z**2)
    light = (
        x * (light_x / light_length)
        + (-y) * (light_y / light_length)
        + z * (light_z / light_length)
    )
    shading = 0.52 + 0.48 * np.clip(light, 0, 1)
    edge_alpha = np.clip(
        (1 - np.sqrt(np.clip(radius_squared, 0, 1))) * radius,
        0,
        1,
    )
    return mask, x, y, z, shading, edge_alpha


def _globe_frame(
    texture: Image.Image,
    angle_degrees: float,
    size: int,
    *,
    axis: str = "y",
    rotation_degrees: float = 0.0,
) -> Image.Image:
    mask, x, y, z, shading, edge_alpha = _globe_projection(size)
    texture_width, texture_height = texture.size

    axis = axis.casefold()
    if axis not in {"x", "y", "z"}:
        raise ValueError("Rotation axis must be x, y, or z.")
    radians = math.radians(angle_degrees + rotation_degrees)
    rotation_cos = math.cos(radians)
    rotation_sin = math.sin(radians)
    x_values = x[mask]
    y_values = -y[mask]
    z_values = z[mask]
    if axis == "x":
        rotated_x = x_values
        rotated_y = y_values * rotation_cos - z_values * rotation_sin
        rotated_z = y_values * rotation_sin + z_values * rotation_cos
    elif axis == "z":
        rotated_x = x_values * rotation_cos - y_values * rotation_sin
        rotated_y = x_values * rotation_sin + y_values * rotation_cos
        rotated_z = z_values
    else:
        rotated_x = x_values * rotation_cos + z_values * rotation_sin
        rotated_y = y_values
        rotated_z = -x_values * rotation_sin + z_values * rotation_cos
    longitude = np.arctan2(rotated_x, rotated_z)
    latitude = np.arcsin(np.clip(rotated_y, -1, 1))
    u_values = np.mod(longitude / (2 * math.pi) + 0.5, 1)
    v_values = np.clip(0.5 - latitude / math.pi, 0, 1)
    source_x = u_values * texture_width
    source_y = v_values * (texture_height - 1)
    if fish_native is not None and hasattr(fish_native, "globe_pixels"):
        samples = np.stack(
            (source_x, source_y, shading[mask], edge_alpha[mask]), axis=1, dtype="<f4"
        )
        rgba = texture if texture.mode == "RGBA" else texture.convert("RGBA")
        rendered = fish_native.globe_pixels(
            rgba.tobytes(), texture_width, texture_height, samples.tobytes()
        )
        output = np.zeros((size, size, 4), dtype=np.uint8)
        output[mask] = np.frombuffer(rendered, dtype=np.uint8).reshape(-1, 4)
        return Image.fromarray(output, "RGBA")
    pixels = np.asarray(texture.convert("RGBA"), dtype=np.float32)
    x0 = np.floor(source_x).astype(np.int32) % texture_width
    x1 = (x0 + 1) % texture_width
    y0 = np.floor(source_y).astype(np.int32)
    y1 = np.minimum(y0 + 1, texture_height - 1)
    x_weight = (source_x - np.floor(source_x))[:, None]
    y_weight = (source_y - y0)[:, None]

    top = pixels[y0, x0] * (1 - x_weight) + pixels[y0, x1] * x_weight
    bottom = pixels[y1, x0] * (1 - x_weight) + pixels[y1, x1] * x_weight
    sampled = top * (1 - y_weight) + bottom * y_weight
    sampled[:, :3] *= shading[mask, None]
    sampled[:, 3] *= edge_alpha[mask]

    output = np.zeros((size, size, 4), dtype=np.uint8)
    output[mask] = np.clip(sampled, 0, 255).astype(np.uint8)
    return Image.fromarray(output, "RGBA")


def _render_animated_spin3d(
    opened: Image.Image,
    tilt: float,
    zoom: float,
    speed: float,
    clockwise: bool,
) -> tuple[list[Image.Image], list[int]]:
    frame_starts, total_duration = _spin3d_source_timeline(opened)
    timestamps, durations = _spin3d_animation_timing(total_duration)
    direction = -1 if clockwise else 1
    rotations = _spin3d_animation_rotations(total_duration, speed)
    source_index = 0
    prepared_index = -1
    prepared_source: Image.Image | None = None
    frames: list[Image.Image] = []

    for timestamp in timestamps:
        while (
            source_index + 1 < len(frame_starts)
            and frame_starts[source_index + 1] <= timestamp
        ):
            source_index += 1

        if source_index != prepared_index:
            opened.seek(source_index)
            prepared_source = _prepare_spin3d_source(
                opened.convert("RGBA"),
                SPIN3D_ANIMATED_SIZE,
            )
            prepared_index = source_index

        if prepared_source is None:
            raise ValueError("That GIF does not contain any usable frames.")

        angle = direction * timestamp * 360 * rotations / total_duration
        frames.append(_spin3d_frame(prepared_source, angle, tilt, zoom))

    return frames, durations


def _render_animated_globe(
    opened: Image.Image,
    speed: float,
    clockwise: bool,
    axis: str = "y",
    rotation: float = 0.0,
) -> tuple[list[Image.Image], list[int]]:
    frame_starts, total_duration = _spin3d_source_timeline(opened)
    timestamps, durations = _spin3d_animation_timing(total_duration)
    rotations = _spin3d_animation_rotations(total_duration, speed)
    direction = -1 if clockwise else 1
    source_index = 0
    prepared_index = -1
    texture: Image.Image | None = None
    frames: list[Image.Image] = []

    for timestamp in timestamps:
        while (
            source_index + 1 < len(frame_starts)
            and frame_starts[source_index + 1] <= timestamp
        ):
            source_index += 1

        if source_index != prepared_index:
            opened.seek(source_index)
            texture = _prepare_globe_texture(opened.convert("RGBA"))
            prepared_index = source_index

        if texture is None:
            raise ValueError("That GIF does not contain any usable frames.")

        angle = direction * timestamp * 360 * rotations / total_duration
        frames.append(
            _globe_frame(
                texture,
                angle,
                GLOBE_ANIMATED_SIZE,
                axis=axis,
                rotation_degrees=rotation,
            )
        )

    return frames, durations


@to_thread
def make_spin3d(
    image_bytes: bytes,
    tilt: float,
    zoom: float,
    speed: float,
    clockwise: bool,
    max_bytes: int,
) -> BytesIO:
    try:
        opened = Image.open(BytesIO(image_bytes))
    except UnidentifiedImageError as error:
        raise ValueError("Spin3D currently requires an image or GIF.") from error

    if opened.width * opened.height > 25_000_000:
        raise ValueError("Images are limited to 25 million pixels.")

    frame_count = int(getattr(opened, "n_frames", 1))
    if getattr(opened, "is_animated", False) and frame_count > 1:
        frames, frame_duration = _render_animated_spin3d(
            opened,
            tilt,
            zoom,
            speed,
            clockwise,
        )
    else:
        opened.seek(0)
        image = ImageOps.exif_transpose(opened).convert("RGBA")
        source = _prepare_spin3d_source(image)
        frame_count, frame_duration = _spin3d_timing(speed)
        direction = -1 if clockwise else 1
        frames = [
            _spin3d_frame(
                source,
                direction * frame_index * 360 / frame_count,
                tilt,
                zoom,
            )
            for frame_index in range(frame_count)
        ]

    output = _encode_spin3d(frames, frame_duration)
    if output.getbuffer().nbytes <= max_bytes:
        return output

    for size in (448, 384, 320, 256):
        if size >= frames[0].width:
            continue
        resized = [
            frame.resize((size, size), Image.Resampling.LANCZOS) for frame in frames
        ]
        output = _encode_spin3d(resized, frame_duration)
        if output.getbuffer().nbytes <= max_bytes:
            return output

    raise ValueError("The Spin3D GIF is too large for this server.")


@to_thread
def make_globe(
    image_bytes: bytes,
    speed: float,
    clockwise: bool,
    max_bytes: int,
    *,
    axis: str = "y",
    rotation: float = 0.0,
) -> BytesIO:
    try:
        opened = Image.open(BytesIO(image_bytes))
    except UnidentifiedImageError as error:
        raise ValueError("Globe currently requires an image or GIF.") from error

    if opened.width * opened.height > 25_000_000:
        raise ValueError("Images are limited to 25 million pixels.")

    frame_count = int(getattr(opened, "n_frames", 1))
    if getattr(opened, "is_animated", False) and frame_count > 1:
        frames, frame_duration = _render_animated_globe(
            opened,
            speed,
            clockwise,
            axis,
            rotation,
        )
    else:
        opened.seek(0)
        texture = _prepare_globe_texture(ImageOps.exif_transpose(opened))
        frame_count, frame_duration = _spin3d_timing(speed)
        direction = -1 if clockwise else 1
        frames = [
            _globe_frame(
                texture,
                direction * frame_index * 360 / frame_count,
                GLOBE_SIZE,
                axis=axis,
                rotation_degrees=rotation,
            )
            for frame_index in range(frame_count)
        ]

    output = _encode_spin3d(frames, frame_duration)
    if output.getbuffer().nbytes <= max_bytes:
        return output

    for size in (320, 256, 192):
        if size >= frames[0].width:
            continue
        resized = [
            frame.resize((size, size), Image.Resampling.LANCZOS) for frame in frames
        ]
        output = _encode_spin3d(resized, frame_duration)
        if output.getbuffer().nbytes <= max_bytes:
            return output

    raise ValueError("The globe GIF is too large for this server.")


@to_thread
def make_caption(
    img_bytes: bytes,
    caption_text: str,
    inline_images: dict[str, bytes] | None = None,
    *,
    force_gif: bool = False,
) -> tuple[BytesIO, str]:
    import os as _os
    import tempfile

    try:
        src = Image.open(BytesIO(img_bytes))
    except UnidentifiedImageError:
        with tempfile.TemporaryDirectory(prefix="fishie-caption-") as temp_dir:
            tmp_path = _os.path.join(temp_dir, "input.mp4")
            animated_caption = inline_animation_duration(inline_images or {})
            overlay_path = _os.path.join(
                temp_dir,
                "overlay.gif" if animated_caption else "overlay.png",
            )
            out_path = _os.path.join(temp_dir, "output.mp4")
            gif_path = _os.path.join(temp_dir, "output.gif")
            with open(tmp_path, "wb") as f:
                f.write(img_bytes)
            info = probe_media_json(
                tmp_path,
                select_streams="v:0",
                show_entries="stream=width,height:format=duration",
                timeout=10,
            )
            vw = info["streams"][0]["width"]
            vh = info["streams"][0]["height"]
            duration = float(info.get("format", {}).get("duration") or 0)
            if vw > 4096 or vh > 4096 or duration > 60:
                raise ValueError("Videos are limited to 4096px and 60 seconds.")
            if animated_caption:
                frame_duration = 50
                overlay_frames = [
                    _caption_panel(
                        vw,
                        vh,
                        caption_text,
                        inline_images or {},
                        timestamp_ms,
                    )
                    for timestamp_ms in range(0, animated_caption, frame_duration)
                ]
                overlay_frames[0].save(
                    overlay_path,
                    format="GIF",
                    save_all=True,
                    append_images=overlay_frames[1:],
                    duration=frame_duration,
                    loop=0,
                    disposal=2,
                )
            else:
                overlay = _caption_panel(
                    vw,
                    vh,
                    caption_text,
                    inline_images or {},
                )
                overlay.save(overlay_path)
            caption_height = (
                overlay_frames[0].height if animated_caption else overlay.height
            )
            command = ["ffmpeg", "-y", "-i", tmp_path]
            if animated_caption:
                command.extend(["-stream_loop", "-1"])
            command.extend(
                [
                    "-i",
                    overlay_path,
                    "-filter_complex",
                    (
                        f"[0:v]pad=iw:ih+{caption_height}:0:{caption_height}:"
                        "color=white[base];"
                        "[base][1:v]overlay=0:0:eof_action=repeat[v]"
                    ),
                    "-map",
                    "[v]",
                    "-map",
                    "0:a?",
                    "-t",
                    str(min(60, duration) if duration > 0 else 60),
                    "-c:v",
                    "libx264",
                    "-pix_fmt",
                    "yuv420p",
                    "-c:a",
                    "copy",
                    "-movflags",
                    "+faststart",
                    out_path,
                ]
            )
            run_media_command(
                command,
                timeout=30,
                timeout_message=(
                    "That caption took longer than 30 seconds. "
                    "Try a shorter or smaller file."
                ),
                failure_prefix="Could not caption that media",
            )
            final_path = out_path
            filename = "captioned.mp4"
            if force_gif:
                run_media_command(
                    [
                        "ffmpeg",
                        "-y",
                        "-i",
                        out_path,
                        "-filter_complex",
                        CAPTION_GIF_FILTER,
                        gif_path,
                    ],
                    timeout=30,
                    timeout_message=(
                        "That GIF conversion took longer than 30 seconds. "
                        "Try a shorter or smaller file."
                    ),
                    failure_prefix="Could not convert that caption to GIF",
                )
                final_path = gif_path
                filename = "captioned.gif"
            with open(final_path, "rb") as f:
                result = f.read()
        return BytesIO(result), filename

    frame_pixels = src.width * src.height
    if frame_pixels > 25_000_000:
        raise ValueError("Images are limited to 25 million pixels per frame.")

    is_gif = src.format == "GIF" or getattr(src, "n_frames", 1) > 1

    if is_gif and getattr(src, "n_frames", 1) > 1:
        if frame_pixels * int(getattr(src, "n_frames", 1)) > 100_000_000:
            raise ValueError("Animated images are limited to 100 million total pixels.")
        frames = []
        durations = []
        timestamp_ms = 0
        try:
            while True:
                if len(frames) >= 300:
                    raise ValueError("Animated images are limited to 300 frames.")
                frame = src.convert("RGBA")
                duration = max(20, int(src.info.get("duration") or 100))
                durations.append(duration)
                frames.append(
                    _caption_frame(
                        frame,
                        caption_text,
                        inline_images or {},
                        timestamp_ms,
                    )
                )
                timestamp_ms += duration
                src.seek(src.tell() + 1)
        except EOFError:
            pass
        buf = BytesIO()
        frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            disposal=2,
        )
        buf.seek(0)
        return buf, "captioned.gif"

    animated_caption = inline_animation_duration(inline_images or {})
    if animated_caption:
        frame_duration = 50
        source = src.convert("RGBA")
        frames = [
            _caption_frame(
                source,
                caption_text,
                inline_images or {},
                timestamp_ms,
            )
            for timestamp_ms in range(0, animated_caption, frame_duration)
        ]
        buf = BytesIO()
        frames[0].save(
            buf,
            format="GIF",
            save_all=True,
            append_images=frames[1:],
            duration=frame_duration,
            loop=0,
            disposal=2,
        )
        buf.seek(0)
        return buf, "captioned.gif"

    frame = _caption_frame(src.convert("RGBA"), caption_text, inline_images or {})
    buf = BytesIO()
    if force_gif:
        # A GIF with a single frame (or a GIF whose frame metadata Pillow
        # cannot iterate) should still keep its requested GIF container.
        frame.save(buf, format="GIF", save_all=True, duration=100, loop=0)
        filename = "captioned.gif"
    else:
        frame.save(buf, format="PNG")
        filename = "captioned.png"
    buf.seek(0)
    return buf, filename


def _caption_frame(
    img: Image.Image,
    caption_text: str,
    inline_images: dict[str, bytes] | None = None,
    timestamp_ms: int = 0,
) -> Image.Image:
    panel = _caption_panel(
        img.width,
        img.height,
        caption_text,
        inline_images,
        timestamp_ms,
    )
    new_img = Image.new(
        "RGBA",
        (img.width, img.height + panel.height),
        (255, 255, 255, 255),
    )
    new_img.alpha_composite(panel, (0, 0))
    new_img.alpha_composite(img.convert("RGBA"), (0, panel.height))
    return new_img


def _caption_panel(
    width: int,
    media_height: int,
    caption_text: str,
    inline_images: dict[str, bytes] | None = None,
    timestamp_ms: int = 0,
) -> Image.Image:
    inline_images = inline_images or {}
    padding = max(8, int(width * 0.035))
    max_w = max(1, width - padding * 2)
    max_panel_height = max(
        48,
        min(
            round(max(1, media_height) * 0.45),
            round(width * 0.45),
        ),
    )

    def layout(size: int) -> tuple[Any, list[Any], int, int, int]:
        selected_font = text_font(caption_text, size)
        selected_lines = wrap_inline_text(
            caption_text,
            selected_font,
            size,
            inline_images,
            max_w,
        )
        font_box = selected_font.getbbox("Ag")
        selected_line_h = int(max(size, font_box[3] - font_box[1]))
        selected_gap = max(2, selected_line_h // 5)
        selected_height = (
            len(selected_lines) * selected_line_h
            + max(0, len(selected_lines) - 1) * selected_gap
            + padding * 2
        )
        return (
            selected_font,
            selected_lines,
            selected_line_h,
            selected_gap,
            selected_height,
        )

    minimum_size = 12
    maximum_size = max(minimum_size, min(96, width // 10))
    low = minimum_size
    high = maximum_size
    font, lines, line_h, gap, box_h = layout(minimum_size)
    while low <= high:
        candidate = (low + high) // 2
        candidate_layout = layout(candidate)
        if candidate_layout[-1] <= max_panel_height:
            font_size = candidate
            font, lines, line_h, gap, box_h = candidate_layout
            low = candidate + 1
        else:
            high = candidate - 1
    font_size = int(getattr(font, "size", minimum_size))

    maximum_lines = max(1, (max_panel_height - padding * 2 + gap) // (line_h + gap))
    if len(lines) > maximum_lines:
        lines = lines[:maximum_lines]
        ellipsis = "…"
        while lines[-1] and (
            measure_inline_tokens(lines[-1], font, font_size, inline_images)
            + font.getlength(ellipsis)
            > max_w
        ):
            lines[-1] = lines[-1][:-1]
        lines[-1] = [
            *lines[-1],
            *wrap_inline_text(ellipsis, font, font_size, inline_images, max_w)[0],
        ]
    box_h = len(lines) * line_h + max(0, len(lines) - 1) * gap + padding * 2
    if box_h % 2:
        box_h += 1

    panel = Image.new("RGBA", (width, box_h), (255, 255, 255, 255))

    y = padding
    for line in lines:
        line_width = measure_inline_tokens(line, font, font_size, inline_images)
        draw_inline_tokens(
            panel,
            line,
            (round((panel.width - line_width) / 2), y),
            font=font,
            image_size=font_size,
            assets=inline_images,
            timestamp_ms=timestamp_ms,
            fill="black",
        )
        y += line_h + gap

    return panel


def _atempo_filter(speed: float) -> str:
    remaining = speed
    factors: list[float] = []
    while remaining < 0.5:
        factors.append(0.5)
        remaining /= 0.5
    while remaining > 2.0:
        factors.append(2.0)
        remaining /= 2.0
    factors.append(remaining)
    return ",".join(f"atempo={factor:.6f}" for factor in factors)


def _playback_factor(speed: float) -> float:
    if speed == 0 or abs(speed) < 1 or abs(speed) > 5:
        raise ValueError("Speed must be from -5 to -1 or from 1 to 5.")
    return speed if speed > 0 else 1 / abs(speed)


def _speed_video_sync(
    data: bytes,
    speed: float,
    *,
    start: float = 0.0,
    stop: float = 0.0,
) -> bytes:
    import os
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fishie-speed-") as temp_dir:
        tmp_in = os.path.join(temp_dir, "input.mp4")
        tmp_out = os.path.join(temp_dir, "output.mp4")
        with open(tmp_in, "wb") as tmp:
            tmp.write(data)
        metadata = probe_media_json(
            tmp_in,
            show_entries="stream=codec_type:format=duration",
            timeout=10,
            check=False,
        )
        streams = metadata.get("streams") or []
        has_video = any(stream.get("codec_type") == "video" for stream in streams)
        has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
        if not has_video:
            if has_audio:
                return _speed_audio_sync(data, speed, start=start, stop=stop)
            raise ValueError("Speed requires video, GIF, or audio media.")

        factor = _playback_factor(speed)
        try:
            total_duration = float((metadata.get("format") or {}).get("duration") or 0)
        except (TypeError, ValueError):
            total_duration = 0.0
        if not 0 <= start <= MAX_MEDIA_DURATION or not 0 <= stop <= MAX_MEDIA_DURATION:
            raise ValueError(
                f"Start and stop must be between 0 and {MAX_MEDIA_DURATION:g} seconds."
            )
        end = stop or total_duration or None
        if end is not None and end <= start:
            raise ValueError("Stop must be after start.")
        if total_duration > 0:
            if start >= total_duration:
                raise ValueError("Start must be before the end of the media.")
            end = min(end or total_duration, total_duration)

        command = ["ffmpeg", "-y", "-i", tmp_in]
        full_media = start <= 0 and (
            end is None or total_duration <= 0 or end >= total_duration - 0.001
        )
        even_scale = "scale=trunc(iw/2)*2:trunc(ih/2)*2"
        if full_media:
            filters = [f"[0:v]setpts=(PTS-STARTPTS)/{factor:g},{even_scale}[v]"]
            if has_audio:
                filters.append(f"[0:a]{_atempo_filter(factor)}[a]")
        else:
            segments: list[tuple[float, float | None, bool]] = []
            if start > 0:
                segments.append((0.0, start, False))
            segments.append((start, end, True))
            if end is not None and (
                total_duration <= 0 or end < total_duration - 0.001
            ):
                segments.append((end, None, False))

            video_inputs = "".join(f"[video{index}]" for index in range(len(segments)))
            filters = [f"[0:v]split={len(segments)}{video_inputs}"]
            if has_audio:
                audio_inputs = "".join(
                    f"[audio{index}]" for index in range(len(segments))
                )
                filters.append(f"[0:a]asplit={len(segments)}{audio_inputs}")
            video_outputs: list[str] = []
            audio_outputs: list[str] = []
            for index, (segment_start, segment_end, changed) in enumerate(segments):
                trim = f"trim=start={segment_start:g}"
                atrim = f"atrim=start={segment_start:g}"
                if segment_end is not None:
                    trim += f":end={segment_end:g}"
                    atrim += f":end={segment_end:g}"
                video_pts = f"(PTS-STARTPTS)/{factor:g}" if changed else "PTS-STARTPTS"
                filters.append(
                    f"[video{index}]{trim},setpts={video_pts},{even_scale}[v{index}]"
                )
                video_outputs.append(f"[v{index}]")
                if has_audio:
                    audio_chain = f"[audio{index}]{atrim},asetpts=PTS-STARTPTS"
                    if changed:
                        audio_chain += f",{_atempo_filter(factor)}"
                    filters.append(f"{audio_chain}[a{index}]")
                    audio_outputs.append(f"[a{index}]")
            filters.append(
                f"{''.join(video_outputs)}concat=n={len(segments)}:v=1:a=0[v]"
            )
            if has_audio:
                filters.append(
                    f"{''.join(audio_outputs)}concat=n={len(segments)}:v=0:a=1[a]"
                )

        command.extend(["-filter_complex", ";".join(filters), "-map", "[v]"])
        if has_audio:
            command.extend(["-map", "[a]", "-c:a", "aac", "-b:a", "64k"])
        else:
            command.append("-an")
        command += [
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            tmp_out,
        ]
        run_media_command(
            command,
            timeout=30,
            timeout_message=(
                "That speed change took longer than 30 seconds. "
                "Try a shorter or smaller file."
            ),
            failure_prefix="Could not change that media speed",
        )
        with open(tmp_out, "rb") as f:
            return f.read()


_speed_video = to_thread(_speed_video_sync)


def _speed_audio_sync(
    data: bytes,
    speed: float,
    *,
    start: float = 0.0,
    stop: float = 0.0,
) -> bytes:
    """Change the speed of an audio-only file while preserving untouched ranges."""
    import os
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fishie-speed-audio-") as temp_dir:
        tmp_in = os.path.join(temp_dir, "input.media")
        tmp_out = os.path.join(temp_dir, "output.mp3")
        with open(tmp_in, "wb") as tmp:
            tmp.write(data)
        metadata = probe_media_json(
            tmp_in,
            show_entries="stream=codec_type:format=duration",
            timeout=10,
            check=False,
        )
        streams = metadata.get("streams") or []
        if not any(stream.get("codec_type") == "audio" for stream in streams):
            raise ValueError("That file does not contain an audio track.")
        try:
            total_duration = float((metadata.get("format") or {}).get("duration") or 0)
        except (TypeError, ValueError):
            total_duration = 0.0
        if not 0 <= start <= MAX_MEDIA_DURATION or not 0 <= stop <= MAX_MEDIA_DURATION:
            raise ValueError(
                f"Start and stop must be between 0 and {MAX_MEDIA_DURATION:g} seconds."
            )
        end = stop or total_duration or None
        if end is not None and end <= start:
            raise ValueError("Stop must be after start.")
        if total_duration > 0:
            if start >= total_duration:
                raise ValueError("Start must be before the end of the media.")
            end = min(end or total_duration, total_duration)

        full_media = start <= 0 and (
            end is None or total_duration <= 0 or end >= total_duration - 0.001
        )
        command = ["ffmpeg", "-y", "-i", tmp_in]
        if full_media:
            command.extend(["-af", _atempo_filter(_playback_factor(speed)), "-vn"])
        else:
            factor = _playback_factor(speed)
            segments: list[tuple[float, float | None, bool]] = []
            if start > 0:
                segments.append((0.0, start, False))
            segments.append((start, end, True))
            if end is not None and (
                total_duration <= 0 or end < total_duration - 0.001
            ):
                segments.append((end, None, False))
            labels = "".join(f"[audio{index}]" for index in range(len(segments)))
            filters = [f"[0:a]asplit={len(segments)}{labels}"]
            outputs: list[str] = []
            for index, (segment_start, segment_end, changed) in enumerate(segments):
                trim = f"[audio{index}]atrim=start={segment_start:g}"
                if segment_end is not None:
                    trim += f":end={segment_end:g}"
                chain = f"{trim},asetpts=PTS-STARTPTS"
                if changed:
                    chain += f",{_atempo_filter(factor)}"
                chain += ",aresample=44100,aformat=sample_fmts=fltp"
                label = f"[segment{index}]"
                filters.append(f"{chain}{label}")
                outputs.append(label)
            filters.append(f"{''.join(outputs)}concat=n={len(outputs)}:v=0:a=1[a]")
            command.extend(["-filter_complex", ";".join(filters), "-map", "[a]"])
            command.append("-vn")
        command.extend(["-c:a", "libmp3lame", "-q:a", "2", tmp_out])
        run_media_command(
            command,
            timeout=30,
            timeout_message=(
                "That speed change took longer than 30 seconds. "
                "Try a shorter or smaller file."
            ),
            failure_prefix="Could not change that audio speed",
        )
        with open(tmp_out, "rb") as output:
            return output.read()


_speed_audio = to_thread(_speed_audio_sync)


@to_thread
def _compress_video(data: bytes) -> bytes:
    import os
    import tempfile

    with tempfile.TemporaryDirectory(prefix="fishie-compress-") as temp_dir:
        input_path = os.path.join(temp_dir, "input.mp4")
        output_path = os.path.join(temp_dir, "output.mp4")
        with open(input_path, "wb") as output:
            output.write(data)
        run_media_command(
            [
                "ffmpeg",
                "-y",
                "-i",
                input_path,
                "-c:v",
                "libx264",
                "-crf",
                "28",
                "-preset",
                "fast",
                "-c:a",
                "aac",
                "-b:a",
                "64k",
                "-movflags",
                "+faststart",
                output_path,
            ],
            timeout=30,
            timeout_message=(
                "That compression took longer than 30 seconds. "
                "Try a shorter or smaller file."
            ),
            failure_prefix="Could not compress that video",
        )
        with open(output_path, "rb") as compressed:
            return compressed.read()


def _split_effect_arguments(argument: str) -> list[str]:
    """Keep apostrophes in words literal, including inside quoted flag values."""
    # Mask contractions before shlex can mistake two apostrophes for a quote pair.
    masked = re.sub(r"(?<=\w)'(?=\w)", "\0", argument)
    return [token.replace("\0", "'") for token in shlex.split(masked)]


def _parse_effect_flags(
    argument: str,
    *,
    values: dict[str, tuple[tuple[str, ...], Callable[[str], Any], Any]] | None = None,
    switches: dict[str, tuple[str, ...]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Parse lightweight text-command flags while leaving the media argument."""

    value_specs = dict(values or {})
    # Randomization controls are valid for every media-effect segment. Most
    # effects simply carry these through without changing their deterministic
    # renderer, while random/pipeline effects consume them. Keep the implicit
    # controls out of parsed options when they were not supplied so existing
    # command handlers retain their compact defaults.
    switch_specs = dict(switches or {})
    implicit_switches = {
        name for name in ("norandom", "fullrandom") if name not in switch_specs
    }
    switch_specs.setdefault("norandom", ("nr",))
    switch_specs.setdefault("fullrandom", ("fr",))
    existing_names = {
        name.casefold().lstrip("-")
        for canonical, (names, _, _) in value_specs.items()
        for name in (canonical, *names)
    }
    implicit_timing: set[str] = set()
    if "start" not in existing_names and "from" not in existing_names:
        value_specs["start"] = (("from",), float, 0.0)
        implicit_timing.add("start")
    if "stop" not in existing_names:
        value_specs["stop"] = (("end",), float, 0.0)
        implicit_timing.add("stop")
    aliases: dict[str, tuple[str, Callable[[str], Any]]] = {}
    for canonical, (names, converter, _) in value_specs.items():
        for name in (canonical, *names):
            aliases[name.casefold().lstrip("-")] = (canonical, converter)
    switch_aliases: dict[str, str] = {}
    for canonical, names in switch_specs.items():
        for name in (canonical, *names):
            switch_aliases[name.casefold().lstrip("-")] = canonical

    try:
        tokens = _split_effect_arguments(argument)
    except ValueError as error:
        raise commands.BadArgument(
            "The effect arguments contain an unmatched quote."
        ) from error

    options = {canonical: default for canonical, (_, _, default) in value_specs.items()}
    options.update({canonical: False for canonical in switch_specs})
    supplied_switches: set[str] = set()
    media: list[str] = []
    supplied_values: set[str] = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token == "-" and index + 1 < len(tokens):
            separated_name = tokens[index + 1].casefold().lstrip("-")
            if separated_name in aliases or separated_name in switch_aliases:
                index += 1
                token = f"-{tokens[index]}"
        if not token.startswith("-") or token == "-":
            media.append(token)
            index += 1
            continue

        raw_name, separator, inline_value = token.lstrip("-").partition("=")
        normalized = raw_name.casefold()
        if normalized in switch_aliases:
            options[switch_aliases[normalized]] = True
            supplied_switches.add(switch_aliases[normalized])
            index += 1
            continue
        spec = aliases.get(normalized)
        if spec is None:
            media.append(token)
            index += 1
            continue

        canonical, converter = spec
        if separator:
            raw_value = inline_value
        else:
            index += 1
            if index >= len(tokens):
                raise commands.BadArgument(f"The `{token}` flag requires a value.")
            raw_value = tokens[index]
        if canonical == "overlay" and not separator:
            # Overlay selectors can contain a category and a name, including
            # country names with spaces. Keep consuming non-flag tokens while
            # the combined value is still a valid selector.
            selector_tokens = [raw_value]
            while index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
                candidate = " ".join((*selector_tokens, tokens[index + 1]))
                if _parse_overlay_selector(candidate) is None:
                    break
                selector_tokens.append(tokens[index + 1])
                index += 1
            raw_value = " ".join(selector_tokens)
        try:
            options[canonical] = converter(raw_value)
        except (TypeError, ValueError) as error:
            raise commands.BadArgument(
                f"The `{token}` flag has an invalid value."
            ) from error
        supplied_values.add(canonical)
        index += 1

    for name in implicit_timing - supplied_values:
        options.pop(name, None)
    for name in implicit_switches - supplied_switches:
        options.pop(name, None)
    if options.get("fullrandom") and (
        any(
            values is EXTRA_EFFECTS[name]
            for name in ("dvd", "typewriter", "averagecolors", "datamosh")
        )
        or any(values is flags for flags in STUDIO_FLAGS.values())
    ):
        # Leave only explicit overrides; randomize the other settings at render time.
        options = {
            k: v
            for k, v in options.items()
            if k in supplied_values or k in supplied_switches
        }
    return " ".join(media), options


def _meme_shell_tokens(argument: str) -> list[tuple[str, bool]]:
    """Tokenize meme input while retaining whether a token was quoted.

    ``shlex.split`` is useful for the other effect commands, but meme text has
    one meaningful distinction: a quoted sentence is explicitly kept on one
    line.  ``posix=False`` lets us retain the quote markers so the renderer can
    honour that distinction without changing how escaped spaces are handled.
    """

    lexer = shlex.shlex(argument, posix=False)
    lexer.whitespace_split = True
    lexer.commenters = ""
    raw_tokens = list(lexer)
    result: list[tuple[str, bool]] = []
    for raw in raw_tokens:
        quoted = len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}
        value = raw[1:-1] if quoted else raw
        if quoted:
            # Keep common shell escapes useful in a quoted caption while
            # leaving backslashes in languages such as Russian/Arabic intact.
            value = value.replace("\\\\", "\\")
            if raw[0] == '"':
                value = value.replace('\\"', '"')
            else:
                value = value.replace("\\'", "'")
        result.append((value, quoted))
    return result


def _parse_meme_scale_values(values: Sequence[str]) -> tuple[float, float]:
    """Validate one or two meme text scale values."""

    if not 1 <= len(values) <= 2:
        raise commands.BadArgument(
            "Meme scale requires one value, or top and bottom values."
        )
    try:
        parsed = [float(value) for value in values]
    except (TypeError, ValueError) as error:
        raise commands.BadArgument(
            "Meme scale values must be numbers from 0.1 to 10."
        ) from error
    if any(not math.isfinite(value) or not 0.1 <= value <= 10 for value in parsed):
        raise commands.BadArgument("Meme scale values must be between 0.1 and 10.")
    return parsed[0], parsed[-1]


_MEME_CUSTOM_EMOJI_RE = re.compile(r"^<a?:[^:>]+:\d+>$")
_MEME_USER_MENTION_RE = re.compile(r"<@!?\d+>")


def _parse_meme_argument(
    argument: str,
    *,
    attachment_available: bool = False,
    allow_media: bool = True,
) -> tuple[str, dict[str, Any]]:
    """Parse positional meme text/media and a trailing ``-scale`` flag.

    The first URL is the media source; any later URLs remain part of the
    caption.  With an attachment or reply, omitting a URL leaves the source
    empty so the normal effect resolver can select that message media.
    """

    try:
        entries = _meme_shell_tokens(argument)
    except ValueError as error:
        raise commands.BadArgument(
            "The meme arguments contain an unmatched quote."
        ) from error
    if not entries:
        raise commands.BadArgument("Meme requires text.")

    # Only a *complete* scale expression at the end of the input is a flag.
    # Hyphens are ordinary caption text otherwise.  In particular, an input
    # such as ``meme test -scale test`` must keep ``-scale test`` in the
    # caption instead of producing a parser error.
    scale_values: list[str] | None = None
    scale_index: int | None = None
    # Iterate from the right so a valid trailing expression wins even when
    # an earlier ``-scale`` token is intentionally part of the caption.
    for index in range(len(entries) - 1, -1, -1):
        value, quoted = entries[index]
        if quoted:
            continue
        lowered = value.casefold()
        inline_scale: str | None = None
        if lowered in {"-scale", "--scale"}:
            values: list[str] = []
        elif lowered.startswith("-scale=") or lowered.startswith("--scale="):
            values = []
            inline_scale = value.split("=", 1)[1]
        else:
            continue

        if inline_scale is not None:
            values.append(inline_scale)
        consumed = index + 1
        while consumed < len(entries) and len(values) < 2:
            candidate, candidate_quoted = entries[consumed]
            if candidate_quoted:
                break
            try:
                float(candidate)
            except (TypeError, ValueError):
                break
            values.append(candidate)
            consumed += 1

        # If the token is not followed by one or two numeric values through
        # the end of the command, it is caption text and we keep searching for
        # another (possibly later) valid trailing flag.
        if not values or consumed != len(entries):
            continue
        scale_index = index
        scale_values = values
        entries = entries[:scale_index]
        break

    # A single quoted token is an explicit request to keep the caption as one
    # top line.  A URL before it is still extracted as media.
    media_index: int | None = None
    if allow_media:
        for index, (value, quoted) in enumerate(entries):
            if quoted:
                continue
            candidate = value.strip("<>")
            if _looks_like_url(candidate):
                media_index = index
                break
        if media_index is None and not attachment_available:
            # User mentions and emoji are valid media sources too.  Search
            # the complete positional input so media can be placed before or
            # after the caption just like a URL.  A source is only removed
            # when it is a standalone token; emoji embedded in normal words
            # remains part of the caption.
            for index, (value, quoted) in enumerate(entries):
                if quoted:
                    continue
                if (
                    _MEME_USER_MENTION_RE.fullmatch(value)
                    or _MEME_CUSTOM_EMOJI_RE.fullmatch(value)
                    or TwemojiConverter.is_unicode_emoji(value)
                ):
                    # Require some caption text after removing the source;
                    # otherwise ``meme 😂`` would have no text to render.
                    if len(entries) > 1:
                        media_index = index
                        break

    media = ""
    if media_index is not None:
        raw_media = entries[media_index][0]
        # Angle brackets are Discord's normal wrapper for URLs, but they are
        # part of mention/custom-emoji syntax and must be retained for the
        # media converter to resolve those sources correctly.
        media = (
            raw_media.strip("<>")
            if _looks_like_url(raw_media.strip("<>"))
            else raw_media
        )
        entries = [entry for index, entry in enumerate(entries) if index != media_index]

    text = " ".join(value for value, _ in entries).strip()
    if not text:
        raise commands.BadArgument("Meme requires text.")

    options: dict[str, Any] = {"text": text}
    if scale_values is not None:
        top_scale, bottom_scale = _parse_meme_scale_values(scale_values)
        options["scale_top"] = top_scale
        if len(scale_values) == 2:
            options["scale_bottom"] = bottom_scale
    # Suppress automatic word-boundary splitting for any explicitly quoted
    # caption.  An explicit ``|`` still wins, even inside a quoted caption.
    if len(entries) == 1 and entries[0][1] and "|" not in text:
        options["meme_no_split"] = True
    return media, options


def _parse_bool(value: str) -> bool:
    normalized = value.casefold().strip()
    if normalized in {"1", "true", "yes", "on", "enable", "enabled"}:
        return True
    if normalized in {"0", "false", "no", "off", "disable", "disabled"}:
        return False
    raise ValueError("Expected true or false.")


PipelineFlagValues = dict[str, tuple[tuple[str, ...], Callable[[str], Any], Any]]
PipelineFlagSwitches = dict[str, tuple[str, ...]]
PipelineEffectSpec = tuple[str, PipelineFlagValues, PipelineFlagSwitches]

AUDIO_TIMING_VALUES: PipelineFlagValues = {
    "start": (("from",), float, 0.0),
    "stop": (("end",), float, 0.0),
    "duration": (("length", "d"), float, 0.0),
}


def _audio_values(
    **values: tuple[tuple[str, ...], Callable[[str], Any], Any],
) -> PipelineFlagValues:
    return {**values, **AUDIO_TIMING_VALUES}


EXTRA_EFFECTS: dict[str, PipelineFlagValues] = {
    name: {}
    for name in {
        *editing.LOOKS,
        "boomerang",
        "freeze",
        "unfreeze",
        "frames",
        "normalize",
        "stabilize",
    }
}
for _effect in editing.GENERATORS:
    EXTRA_EFFECTS[_effect] = {"speed": (("s",), float, 1.0)}
    if _effect in {"shake", "ripple", "wave", "pendulum", "jump"}:
        EXTRA_EFFECTS[_effect]["amount"] = (
            ("a",),
            float,
            20.0 if _effect == "jump" else 10.0,
        )
    if _effect in {"dvd", "slideshow", "morph"}:
        EXTRA_EFFECTS[_effect]["second"] = (("other",), str, "")
for _effect in ("dvd", "typewriter"):
    EXTRA_EFFECTS[_effect].update(
        {
            "size": (("canvas", "bgsize", "background-size"), str, ""),
            "background": (("bg", "bgcolor", "background-color"), str, ""),
        }
    )
EXTRA_EFFECTS["dvd"].update(
    {
        "radius": (("r",), int, None),
        "sprite": (("dvd",), str, ""),
    }
)
EXTRA_EFFECTS["typewriter"].update(
    {
        "text": (("t",), str, ""),
        "color": (("colour", "textcolor", "text-color"), str, "white"),
        "fontsize": (("font-size", "textsize"), int, 44),
        "outline": (("border", "outlinecolor", "outline-color"), str, "black"),
        "outlinewidth": (("stroke", "outline-width", "borderwidth"), int, 2),
        "position": (("pos",), str, "center"),
    }
)
EXTRA_SWITCHES: dict[str, PipelineFlagSwitches] = {
    "dvd": {
        "corners": ("corner",),
        "allcorners": ("all-corners",),
        "firstbg": ("first-background",),
        "transparent": ("nobg", "no-background"),
        "spin": ("rotate",),
    },
    "typewriter": {
        "transparent": ("nobg", "no-background"),
        "nooutline": ("no-outline", "noborder"),
        "top": (),
        "bottom": (),
        "left": (),
        "right": (),
    },
}
EXTRA_EFFECTS.update(
    {
        "gifloop": {"plays": (("count",), int, 0)},
        "datamosh": {"chance": ((), int, 35), "repeat": ((), int, 3)},
        "frame": {"at": (("time",), str, "0")},
        "compress": {"size": (("target",), str, "auto")},
        "averagecolors": {"count": (("colors", "n"), int, 6)},
        "cropratio": {"region": (("ratio",), str, "")},
        "croprectangle": {"region": (("rect",), str, "")},
    }
)
POSITIONAL = {
    "gifloop": "plays",
    "frame": "at",
    "compress": "size",
    "averagecolors": "count",
    "cropratio": "region",
    "croprectangle": "region",
    "typewriter": "text",
}

PIPELINE_EFFECTS: dict[str, PipelineEffectSpec] = {
    **{
        key: ("special", flags, EXTRA_SWITCHES.get(key, {}))
        for key, flags in EXTRA_EFFECTS.items()
    },
    "invert": (
        "image",
        {},
        {
            "preserve_transparency": (
                "preserve-transparency",
                "preserve",
                "transparent",
                "keep-alpha",
                "pt",
            )
        },
    ),
    "flip": (
        "image",
        {"direction": (("dir", "d"), str, "horizontal")},
        {},
    ),
    "blur": (
        "image",
        {
            "radius": (("r", "strength"), float, 5.0),
            "blur_type": (("type", "mode", "t"), str, "gaussian"),
            "position": (("pos", "p"), str, ""),
            "shape": (("mask", "s"), str, "square"),
            "size": (("dimensions",), str, ""),
        },
        {},
    ),
    "deepfry": (
        "image",
        {"intensity": (("amount", "i"), float, 1.0)},
        {
            "preserve_transparency": (
                "preserve-transparency",
                "preserve",
                "transparent",
                "keep-alpha",
                "pt",
            )
        },
    ),
    "grayscale": (
        "image",
        {},
        {
            "preserve_transparency": (
                "preserve-transparency",
                "preserve",
                "transparent",
                "keep-alpha",
                "pt",
            )
        },
    ),
    "jpeg": ("image", {"quality": (("q",), int, 8)}, {}),
    "spin": (
        "image",
        {"speed": (("s",), float, 1.0)},
        {"clockwise": ("c",)},
    ),
    "magik": (
        "image",
        {"strength": (("amount", "s"), float, 20.0)},
        {},
    ),
    "gifmagik": (
        "image",
        {
            "strength": (("amount",), float, 20.0),
            "speed": (("s",), float, 1.0),
        },
        {},
    ),
    "cube": (
        "image",
        {
            "speed": (("s",), float, 1.0),
            "axis": (("a",), str, "y"),
            "rotation": (("rotate", "r"), float, 0.0),
        },
        {"clockwise": ("c",)},
    ),
    "pyramid": (
        "image",
        {
            "speed": (("s",), float, 1.0),
            "axis": (("a",), str, "y"),
            "rotation": (("rotate", "r"), float, 0.0),
        },
        {"clockwise": ("c",)},
    ),
    "crop": ("image", {"shape": (("s",), str, "circle")}, {}),
    "mirror": (
        "image",
        {"direction": (("dir", "d"), str, "bottom")},
        {},
    ),
    "swirl": (
        "image",
        {"strength": (("degrees", "s"), float, 180.0)},
        {},
    ),
    "gifswirl": (
        "image",
        {
            "strength": (("degrees",), float, 180.0),
            "speed": (("s",), float, 1.0),
        },
        {},
    ),
    "wiggle": (
        "image",
        {
            "amount": (("strength",), float, 8.0),
            "speed": (("s",), float, 1.0),
        },
        {},
    ),
    "fadein": (
        "image",
        {"duration": (("d",), float, 2.0)},
        {},
    ),
    "fadeout": (
        "image",
        {"duration": (("d",), float, 2.0)},
        {},
    ),
    "lag": (
        "image",
        {
            "amount": (("frames", "a"), int, 4),
            "method": (("type", "m"), str, "random"),
        },
        {"multi": ("multiple", "combine")},
    ),
    "shuffle": ("image", {}, {}),
    "tint": (
        "image",
        {
            "color": (("c",), str, "#5865f2"),
            "amount": (("strength", "a"), float, 0.35),
        },
        {},
    ),
    "implode": (
        "image",
        {"strength": (("amount", "s"), float, 0.5)},
        {},
    ),
    "explode": (
        "image",
        {"strength": (("amount", "s"), float, 0.5)},
        {},
    ),
    "sharpen": (
        "image",
        {"amount": (("strength", "a"), float, 2.0)},
        {},
    ),
    "legoify": ("image", {"size": (("block", "s"), int, 12)}, {}),
    "bounce": (
        "image",
        {
            "amount": (("height", "a"), float, 20.0),
            "speed": (("s",), float, 1.0),
        },
        {},
    ),
    "fisheye": (
        "image",
        {"strength": (("amount", "s"), float, 0.65)},
        {},
    ),
    "sepia": ("image", {"amount": (("strength", "a"), float, 1.0)}, {}),
    "pixelate": ("image", {"size": (("block", "s"), int, 12)}, {}),
    "slidein": (
        "image",
        {
            "direction": (("dir",), str, "left"),
            "duration": (("d",), float, 1.0),
        },
        {},
    ),
    "slideout": (
        "image",
        {
            "direction": (("dir",), str, "left"),
            "duration": (("d",), float, 1.0),
        },
        {},
    ),
    "vignette": (
        "image",
        {"amount": (("strength", "a"), float, 0.65)},
        {},
    ),
    "resize": (
        "image",
        {
            "scale": (("s",), float, 1.0),
            "ratio": (("aspect", "r"), str, ""),
            "size": (("dimensions", "dim"), str, ""),
        },
        {},
    ),
    "text": (
        "special",
        {
            "text": (("t", "content"), str, ""),
            "font": (("f",), str, "Roboto"),
            "size": (("fontsize", "font-size"), int, 48),
            "position": (("pos", "p"), str, "center"),
            "x": (("left",), int, -1),
            "y": (("top",), int, -1),
            "color": (("colour", "c"), str, "#ffffff"),
            "style": (("mode",), str, "outline"),
            "stroke_color": (("stroke-color", "outline-color"), str, "#000000"),
            "stroke_width": (("stroke-width", "outline-width"), int, 0),
            "shadow_color": (("shadow-color",), str, "#000000"),
            "background": (("background-color", "bg"), str, ""),
            "background_opacity": (("background-opacity", "bg-opacity"), int, 160),
            "opacity": (("alpha",), float, 1.0),
            "align": (("alignment",), str, "center"),
            "padding": (("pad",), int, 8),
        },
        {"bold": ("b",)},
    ),
    "combine": (
        "special",
        {
            "second": (("with", "media2", "second-media"), str, ""),
            "position": (("pos", "p"), str, "right"),
            "mode": (("size-mode", "sizing"), str, "resize"),
            "audio": (("audio-mode",), str, "mix"),
        },
        {},
    ),
    "distort": (
        "image",
        {"amount": (("strength", "a"), float, 0.25)},
        {},
    ),
    "grain": ("image", {"amount": (("strength", "a"), float, 20.0)}, {}),
    "rotate": ("image", {"degrees": (("angle", "d"), float, 90.0)}, {}),
    "noise": ("image", {"amount": (("strength", "a"), float, 20.0)}, {}),
    "brightness": ("image", {"amount": (("value", "a"), float, 1.0)}, {}),
    "contrast": ("image", {"amount": (("value", "a"), float, 1.0)}, {}),
    "saturation": ("image", {"amount": (("value", "a"), float, 1.0)}, {}),
    "exposure": ("image", {"stops": (("amount", "s"), float, 0.0)}, {}),
    "hallway": ("image", {"speed": (("s",), float, 1.0)}, {}),
    "parallax": ("image", {"speed": (("s",), float, 1.0)}, {}),
    "huerotate": ("image", {"degrees": (("angle", "d"), float, 180.0)}, {}),
    "zoom": (
        "image",
        {"amount": (("factor", "z"), float, 2.0)},
        {"forever": ("forever", "infinite", "loop")},
    ),
    "squishy": ("image", {"amount": (("strength", "a"), float, 0.18)}, {}),
    "glitch": ("image", {"amount": (("strength", "a"), float, 12.0)}, {}),
    "tremble": ("image", {"amount": (("strength", "a"), float, 8.0)}, {}),
    "quilt": ("image", {"tiles": (("grid", "t"), int, 3)}, {}),
    "removebars": ("image", {}, {}),
    "removecaption": ("image", {}, {}),
    "removeoutrotiktok": ("video", {}, {}),
    "removeoutroreels": ("video", {}, {}),
    "enlarge": ("image", {"amount": (("factor", "s"), float, 2.0)}, {}),
    "falsecolor": ("image", {}, {}),
    "watercolor": ("image", {}, {}),
    "oilpaint": ("image", {}, {}),
    "meme": ("special", {"text": (("t",), str, "")}, {}),
    "random": (
        "image",
        {"category": (("type",), str, "all")},
        {
            "norandom": ("nr",),
            "fullrandom": ("fr",),
        },
    ),
    "caption": ("special", {"text": (("t",), str, "")}, {}),
    "convert": ("special", {"format": (("f",), str, "mp4")}, {}),
    "togif": ("special", {}, {}),
    "globe": (
        "special",
        {
            "speed": (("s",), float, 1.0),
            "axis": (("a",), str, "y"),
            "rotation": (("rotate", "r"), float, 0.0),
        },
        {"clockwise": ("c",)},
    ),
    "overlayflag": (
        "special",
        {
            "flag": (("f",), str, "pride"),
            "opacity": (("o", "op"), float, 35.0),
        },
        {},
    ),
    "overlay": (
        "special",
        {
            "overlay": (("second", "o"), str, ""),
            "opacity": (("alpha", "op"), float, 70.0),
            "scale": (("s",), float, 1.0),
            "size": (("dimensions", "dim"), str, ""),
            "position": (("pos", "p"), str, "center"),
            "x": (("left",), int, 0),
            "y": (("top",), int, 0),
            "start": (("from",), float, 0.0),
            "stop": (("end",), float, 0.0),
        },
        {
            "stretch": ("fill",),
            "extend": ("extend",),
            "no_audio": ("no-audio", "mute-audio"),
        },
    ),
    "speed": (
        "special",
        {
            "speed": (("s",), float, 2.0),
            "start": (("from",), float, 0.0),
            "stop": (("end",), float, 0.0),
        },
        {},
    ),
    "spin3d": (
        "special",
        {
            "tilt": (("t",), float, 15.0),
            "zoom": (("z",), float, 1.5),
            "speed": (("s",), float, 1.0),
        },
        {"clockwise": ("c",)},
    ),
    "reverse": ("video", _audio_values(), {}),
    "volume": (
        "video",
        _audio_values(volume=(("amount", "v"), float, 1.0)),
        {},
    ),
    "bassboost": (
        "video",
        _audio_values(gain=(("amount", "g"), float, 12.0)),
        {},
    ),
    "basslower": (
        "video",
        _audio_values(gain=(("amount", "g"), float, 12.0)),
        {},
    ),
    "audioreverse": ("video", _audio_values(), {}),
    "audioreverb": (
        "video",
        _audio_values(room=(("amount", "r"), float, 0.5)),
        {},
    ),
    "extract": ("video", {}, {}),
    "audioreplace": (
        "special",
        {"audio": (("second", "a"), str, "")},
        {},
    ),
    "audiooverlay": (
        "special",
        {
            "audio": (("second", "a"), str, ""),
            "at": (("time",), float, 0.0),
            "source_start": (("start", "source-start", "trim-start"), float, 0.0),
            "source_stop": (
                ("stop", "source-stop", "cutoff", "trim-stop"),
                float,
                0.0,
            ),
            "duration": (("length", "d"), float, 0.0),
            "volume": (("v",), float, 1.0),
            "pitch": (("semitones", "p"), float, 0.0),
        },
        {"random_time": ("random-time", "rt")},
    ),
    "soundeffect": (
        "special",
        {
            "effect": (("id", "name", "e"), str, "random"),
            "at": (("time",), float, 0.0),
            "source_start": (("start", "source-start", "trim-start"), float, 0.0),
            "source_stop": (
                ("stop", "source-stop", "cutoff", "trim-stop"),
                float,
                0.0,
            ),
            "duration": (("length", "d"), float, 0.0),
            "volume": (("v",), float, 1.0),
            "pitch": (("semitones", "p"), float, 0.0),
            "speed": (("tempo", "s"), float, 1.0),
            "random_time": (("random-time", "rt"), _parse_bool, True),
            "fade_in": (("fade-in", "fadein"), float, 0.0),
            "fade_out": (("fade-out", "fadeout"), float, 0.0),
        },
        {
            "loop": ("repeat",),
            "norandom": ("nr",),
            "fullrandom": ("fr",),
        },
    ),
    "adhd": ("video", {}, {}),
    "audiodestroy": (
        "video",
        _audio_values(amount=(("strength", "a"), int, 6)),
        {},
    ),
    "audiocompress": (
        "video",
        _audio_values(ratio=(("r",), float, 4.0)),
        {},
    ),
    "channelscombine": ("video", _audio_values(), {}),
    "audiopitch": (
        "video",
        _audio_values(semitones=(("amount", "s"), float, 3.0)),
        {},
    ),
    "audiounderwater": ("video", _audio_values(), {}),
    "audionightcore": ("video", _audio_values(), {}),
    "audiodeepvoice": ("video", _audio_values(), {}),
    "audiosurround": ("video", _audio_values(), {}),
    "audioecho": ("video", _audio_values(), {}),
}

PIPELINE_EFFECT_ALIASES = {
    "to-gif": "togif",
    "makegif": "togif",
    "make-gif": "togif",
    "average-colors": "averagecolors",
    "avgcolors": "averagecolors",
    "amagik": "gifmagik",
    "animatedmagik": "gifmagik",
    "gmagik": "gifmagik",
    "aswirl": "gifswirl",
    "animatedswirl": "gifswirl",
    "gswirl": "gifswirl",
    "fade-in": "fadein",
    "fade-out": "fadeout",
    "slide-in": "slidein",
    "slide-out": "slideout",
    "greyscale": "grayscale",
    "legofy": "legoify",
    "size": "resize",
    "addtext": "text",
    "rotation": "rotate",
    "bassreduce": "basslower",
    "audiochannelscombine": "channelscombine",
    "audiomono": "channelscombine",
    "sound-effect": "soundeffect",
    "sound_effect": "soundeffect",
    "sfx": "soundeffect",
    "audio-overlay": "audiooverlay",
    "audio_overlay": "audiooverlay",
    "hue": "huerotate",
    "hueshift": "huerotate",
    "remove-bars": "removebars",
    "remove-caption": "removecaption",
    "remove-outro-tiktok": "removeoutrotiktok",
    "remove-outro-reels": "removeoutroreels",
    "outro-tiktok": "removeoutrotiktok",
    "outro-reels": "removeoutroreels",
    "deep-voice": "audiodeepvoice",
    "underwater": "audiounderwater",
    "nightcore": "audionightcore",
    "deepvoice": "audiodeepvoice",
    "surround": "audiosurround",
    "echo": "audioecho",
    "pitch": "audiopitch",
    "overlayimage": "overlay",
    "overlayvideo": "overlay",
}

NumericBounds = tuple[float, float, bool]

# Numeric options are normalized once at the command boundary. The final bool
# marks integer-only values. Keeping the ranges here gives text commands, app
# commands, random pipelines, and API callers the same behavior.
EFFECT_NUMERIC_BOUNDS: dict[str, dict[str, NumericBounds]] = {
    "blur": {"radius": (0.1, 50, False)},
    "deepfry": {"intensity": (0.25, 3, False)},
    "jpeg": {"quality": (1, 50, True)},
    "spin": {"speed": (0.25, 4, False)},
    "magik": {"strength": (1, 80, False)},
    "gifmagik": {
        "strength": (1, 80, False),
        "speed": (0.25, 4, False),
    },
    "cube": {
        "speed": (0.25, 4, False),
        "rotation": (-360, 360, False),
    },
    "pyramid": {
        "speed": (0.25, 4, False),
        "rotation": (-360, 360, False),
    },
    "swirl": {"strength": (-720, 720, False)},
    "gifswirl": {
        "strength": (-720, 720, False),
        "speed": (0.25, 4, False),
    },
    "wiggle": {
        "amount": (1, 30, False),
        "speed": (0.25, 4, False),
    },
    "fadein": {"duration": (0.1, 10, False)},
    "fadeout": {"duration": (0.1, 10, False)},
    "lag": {"amount": (2, 12, True)},
    "tint": {"amount": (0, 1, False)},
    "implode": {"strength": (0, 1, False)},
    "explode": {"strength": (0, 1, False)},
    "sharpen": {"amount": (0, 5, False)},
    "legoify": {"size": (3, 64, True)},
    "bounce": {
        "amount": (1, 100, False),
        "speed": (0.25, 4, False),
    },
    "fisheye": {"strength": (0, 1, False)},
    "sepia": {"amount": (0, 1, False)},
    "pixelate": {"size": (2, 128, True)},
    "slidein": {"duration": (0.1, 10, False)},
    "slideout": {"duration": (0.1, 10, False)},
    "vignette": {"amount": (0, 1, False)},
    "resize": {"scale": (0.1, 4, False)},
    "text": {
        "size": (8, 512, True),
        "x": (-1, 4096, True),
        "y": (-1, 4096, True),
        "stroke_width": (0, 32, True),
        "background_opacity": (0, 255, True),
        "opacity": (0, 1, False),
        "padding": (0, 256, True),
    },
    "distort": {"amount": (-1, 1, False)},
    "grain": {"amount": (0, 100, False)},
    "rotate": {"degrees": (-3600, 3600, False)},
    "noise": {"amount": (0, 100, False)},
    "brightness": {"amount": (0, 4, False)},
    "contrast": {"amount": (0, 4, False)},
    "saturation": {"amount": (0, 4, False)},
    "exposure": {"stops": (-5, 5, False)},
    "hallway": {"speed": (0.25, 4, False)},
    "parallax": {"speed": (0.25, 4, False)},
    "huerotate": {"degrees": (-3600, 3600, False)},
    "zoom": {"amount": (1, 4, False)},
    "squishy": {"amount": (0, 1, False)},
    "glitch": {"amount": (0, 100, False)},
    "tremble": {"amount": (1, 30, False)},
    "quilt": {"tiles": (2, 12, True)},
    "enlarge": {"amount": (1, 4, False)},
    "globe": {
        "speed": (0.25, 3, False),
        "rotation": (-360, 360, False),
    },
    "overlayflag": {
        "opacity": (0, 100, False),
        "start": (0, MAX_MEDIA_DURATION, False),
        "stop": (0, MAX_MEDIA_DURATION, False),
    },
    "overlay": {
        "opacity": (0, 100, False),
        "scale": (0.05, 2, False),
        "x": (-4096, 4096, True),
        "y": (-4096, 4096, True),
        "start": (0, MAX_MEDIA_DURATION, False),
        "stop": (0, MAX_MEDIA_DURATION, False),
    },
    "speed": {
        "speed": (-5, 5, False),
        "start": (0, MAX_MEDIA_DURATION, False),
        "stop": (0, MAX_MEDIA_DURATION, False),
    },
    "spin3d": {
        "tilt": (-360, 360, False),
        "zoom": (-3, 3, False),
        "speed": (0.25, 3, False),
    },
    "volume": {"volume": (0, 10, False)},
    "bassboost": {"gain": (1, 30, False)},
    "basslower": {"gain": (1, 30, False)},
    "audioreverb": {"room": (0.1, 1, False)},
    "audiodestroy": {"amount": (2, 12, True)},
    "audiocompress": {"ratio": (1, 20, False)},
    "audiopitch": {"semitones": (-12, 12, False)},
    "audiooverlay": {
        "at": (0, MAX_MEDIA_DURATION, False),
        "source_start": (0, MAX_MEDIA_DURATION, False),
        "source_stop": (0, MAX_MEDIA_DURATION, False),
        "duration": (0, MAX_MEDIA_DURATION, False),
        "volume": (0, 5, False),
        "pitch": (-12, 12, False),
    },
    "soundeffect": {
        "at": (0, MAX_MEDIA_DURATION, False),
        "source_start": (0, MAX_MEDIA_DURATION, False),
        "source_stop": (0, MAX_MEDIA_DURATION, False),
        "duration": (0, MAX_MEDIA_DURATION, False),
        "volume": (0, 5, False),
        "pitch": (-12, 12, False),
        "speed": (0.25, 4, False),
        "fade_in": (0, 30, False),
        "fade_out": (0, 30, False),
    },
}

AUDIO_TIMED_EFFECTS = {
    "reverse",
    "volume",
    "bassboost",
    "basslower",
    "audioreverse",
    "audioreverb",
    "audiodestroy",
    "audiocompress",
    "channelscombine",
    "audiopitch",
    "audiounderwater",
    "audionightcore",
    "audiodeepvoice",
    "audiosurround",
    "audioecho",
}
for _timed_effect in AUDIO_TIMED_EFFECTS:
    EFFECT_NUMERIC_BOUNDS.setdefault(_timed_effect, {}).update(
        {
            "start": (0, MAX_MEDIA_DURATION, False),
            "stop": (0, MAX_MEDIA_DURATION, False),
            "duration": (0, MAX_MEDIA_DURATION, False),
        }
    )

VIDEO_TIMED_VISUAL_EFFECTS = {
    effect for effect, (engine, _, _) in PIPELINE_EFFECTS.items() if engine == "image"
}
for _timed_effect in VIDEO_TIMED_VISUAL_EFFECTS:
    EFFECT_NUMERIC_BOUNDS.setdefault(_timed_effect, {}).update(
        {
            "start": (0, MAX_MEDIA_DURATION, False),
            "stop": (0, MAX_MEDIA_DURATION, False),
        }
    )

# The standalone ``random`` command forwards its timing window to the effect
# it selects. Keep the flags discoverable in help even though the concrete
# range is applied after that selection.
EFFECT_NUMERIC_BOUNDS["random"] = {
    "start": (0, MAX_MEDIA_DURATION, False),
    "stop": (0, MAX_MEDIA_DURATION, False),
}

EFFECT_CATEGORICAL_CHOICES: dict[str, dict[str, tuple[str, ...]]] = {
    "cube": {"axis": ("x", "y", "z")},
    "pyramid": {"axis": ("x", "y", "z")},
    "globe": {"axis": ("x", "y", "z")},
    "blur": {
        "blur_type": ("gaussian", "box", "motion", "pixel"),
        "shape": ("square", "rectangle", "circle", "triangle"),
    },
    "flip": {"direction": ("horizontal", "vertical")},
    "mirror": {"direction": ("top", "bottom", "left", "right")},
    "crop": {"shape": ("circle", "triangle")},
    "slidein": {"direction": ("left", "right", "top", "bottom")},
    "slideout": {"direction": ("left", "right", "top", "bottom")},
    "lag": {"method": ("random", "freeze", "stutter", "drop", "jitter")},
    "overlayflag": {
        "flag": tuple(
            dict.fromkeys(
                name
                for name in PRIDE_FLAGS
                if name not in {"rainbow", "gay", "bi", "nb", "ace", "aro"}
            )
        )
    },
    "soundeffect": {
        "effect": tuple(str(effect.id) for effect in audio_effect_catalog())
    },
    "combine": {
        "position": ("top", "bottom", "left", "right"),
        "mode": ("resize", "stretch", "original"),
        "audio": ("mix", "first", "second", "none"),
    },
}


def _format_numeric(value: float | int) -> str:
    return f"{value:g}" if isinstance(value, float) else str(value)


def _normalize_effect_options(
    effect: str,
    options: dict[str, Any],
    *,
    media_duration: float = 0.0,
) -> tuple[dict[str, Any], list[str]]:
    normalized = options.copy()
    adjustments: list[str] = []
    for name, (minimum, maximum, integer) in EFFECT_NUMERIC_BOUNDS.get(
        effect, {}
    ).items():
        if name not in normalized:
            continue
        original = normalized[name]
        try:
            numeric = float(original)
        except (TypeError, ValueError):
            continue
        effective_maximum = maximum
        if media_duration > 0 and name in {"start", "stop", "duration"}:
            effective_maximum = min(effective_maximum, media_duration)
        clamped = min(max(numeric, minimum), effective_maximum)
        value: float | int = int(round(clamped)) if integer else clamped
        normalized[name] = value
        if numeric != float(value):
            adjustments.append(
                f"Rounded {effect} {name} from {_format_numeric(numeric)} to "
                f"{_format_numeric(value)} (allowed "
                f"{_format_numeric(minimum)}–{_format_numeric(effective_maximum)})"
            )
    for name in ("start", "stop"):
        if name not in normalized or name in EFFECT_NUMERIC_BOUNDS.get(effect, {}):
            continue
        numeric = float(normalized[name])
        maximum = media_duration if media_duration > 0 else MAX_MEDIA_DURATION
        clamped = min(max(numeric, 0), maximum)
        normalized[name] = clamped
        if numeric != clamped:
            adjustments.append(
                f"Rounded {effect} {name} from {_format_numeric(numeric)} to "
                f"{_format_numeric(clamped)} (allowed 0–{_format_numeric(maximum)})"
            )
    return normalized, adjustments


def _renderer_effect_options(
    effect: str,
    options: dict[str, Any],
) -> dict[str, Any]:
    rendered = options.copy()
    if effect in {"overlay", "overlayflag"}:
        rendered["opacity"] = float(rendered.get("opacity", 100)) / 100
    return rendered


PIPELINE_QUALIFIED_EFFECTS: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {
    ("crop", "ratio"): ("cropratio", {}),
    ("crop", "rectangle"): ("croprectangle", {}),
    ("crop", "circle"): ("crop", {"shape": "circle"}),
    ("crop", "triangle"): ("crop", {"shape": "triangle"}),
    ("fade", "in"): ("fadein", {}),
    ("fade", "out"): ("fadeout", {}),
    ("mirror", "bottom"): ("mirror", {"direction": "bottom"}),
    ("mirror", "left"): ("mirror", {"direction": "left"}),
    ("mirror", "right"): ("mirror", {"direction": "right"}),
    ("mirror", "top"): ("mirror", {"direction": "top"}),
    ("overlay", "flag"): ("overlayflag", {}),
    ("overlay", "image"): ("overlay", {"overlay": "image"}),
    ("overlay", "video"): ("overlay", {"overlay": "video"}),
    ("bass", "boost"): ("bassboost", {}),
    ("bass", "lower"): ("basslower", {}),
    ("audio", "reverse"): ("audioreverse", {}),
    ("audio", "reverb"): ("audioreverb", {}),
    ("audio", "extract"): ("extract", {}),
    ("audio", "replace"): ("audioreplace", {}),
    ("audio", "destroy"): ("audiodestroy", {}),
    ("audio", "compress"): ("audiocompress", {}),
    ("audio", "channels-combine"): ("channelscombine", {}),
    ("audio", "pitch"): ("audiopitch", {}),
    ("audio", "underwater"): ("audiounderwater", {}),
    ("audio", "nightcore"): ("audionightcore", {}),
    ("audio", "deepvoice"): ("audiodeepvoice", {}),
    ("audio", "surround"): ("audiosurround", {}),
    ("audio", "echo"): ("audioecho", {}),
    ("audio", "adhd"): ("adhd", {}),
    ("audio", "overlay"): ("audiooverlay", {}),
    ("audio", "sound-effect"): ("soundeffect", {}),
    ("audio", "soundeffect"): ("soundeffect", {}),
    ("audio", "sfx"): ("soundeffect", {}),
    ("audio", "random"): ("random", {"category": "audio"}),
    ("overlay", "random"): ("random", {"category": "overlay"}),
    ("random", "audio"): ("random", {"category": "audio"}),
    ("random", "overlay"): ("random", {"category": "overlay"}),
    ("random", "visual"): ("random", {"category": "visual"}),
    ("random", "generator"): ("random", {"category": "generator"}),
    ("remove", "bars"): ("removebars", {}),
    ("remove", "caption"): ("removecaption", {}),
    ("remove", "outro-tiktok"): ("removeoutrotiktok", {}),
    ("remove", "outro-reels"): ("removeoutroreels", {}),
}
PIPELINE_TRIPLE_EFFECTS: dict[tuple[str, str, str], tuple[str, dict[str, Any]]] = {
    ("remove", "outro", "tiktok"): ("removeoutrotiktok", {}),
    ("remove", "outro", "reels"): ("removeoutroreels", {}),
}
MAX_PIPELINE_EFFECTS = 67
PIPELINE_REPEAT_RE = re.compile(r"^x(?P<count>\d+)$", re.IGNORECASE)
PIPELINE_EFFECT_REPEAT_RE = re.compile(
    r"^(?P<effect>[a-z][a-z0-9_-]*?)x(?P<count>\d+)$", re.IGNORECASE
)


# Text commands and run use the same local effect metadata. Keep legacy
# renderers and slash signatures intact when no new flags are supplied.
STUDIO_FLAGS: dict[str, PipelineFlagValues] = {}
STUDIO_SWITCHES: dict[str, PipelineFlagSwitches] = {}
for _effect, (_, _defaults) in studio.SPECS.items():
    _values: PipelineFlagValues = {}
    _switches: PipelineFlagSwitches = {}
    for _key, _default in _defaults.items():
        _aliases = {
            "second": ("with",),
            "text": ("t",),
            "blur_type": ("type",),
            "colors": ("colours",),
            "grid": ("tiles",),
            "strength": ("s", "amount") if _effect in studio.LEGACY else (),
            "size": ("block", "s") if _effect == "pixelate" else (),
            "radius": ("r",),
            "amplitude": ("amount", "a"),
            "color": ("colour",),
            "animate": ("gif", "animated"),
        }.get(_key, ())
        if _default is True:
            _switches["mono"] = ("monochrome",)
            _values[_key] = (_aliases, _parse_bool, True)
        elif _default is False:
            _switches[_key] = _aliases
        else:
            _values[_key] = (_aliases, type(_default), _default)
    STUDIO_FLAGS[_effect] = _values
    STUDIO_SWITCHES[_effect] = _switches
    if _effect not in studio.LEGACY:
        PIPELINE_EFFECTS[_effect] = ("special", _values, _switches)
PIPELINE_EFFECT_ALIASES.update(studio.ALIASES)
PIPELINE_EFFECT_ALIASES["seesaw"] = "boomerang"
PIPELINE_EFFECT_ALIASES["paint"] = "oilpaint"
PIPELINE_QUALIFIED_EFFECTS["paint", "gif"] = ("oilpaint", {"animate": True})
PIPELINE_QUALIFIED_EFFECTS.update(
    {key: (name, {}) for key, name in studio.QUALIFIED.items()}
)
PIPELINE_QUALIFIED_EFFECTS.update(
    {(name, "gif"): (name, {"animate": True}) for name in studio.RAMP}
)
PIPELINE_QUALIFIED_EFFECTS["wordcloud", "user"] = ("wordcloud", {"_target": True})


def _studio_arguments(
    effect: str, argument: str, *, direct: bool
) -> tuple[str, dict[str, Any]]:
    rest, opts = _parse_effect_flags(
        argument, values=STUDIO_FLAGS[effect], switches=STUDIO_SWITCHES[effect]
    )
    tokens = rest.split()
    source = ""
    if direct and effect not in studio.GENERATORS:
        media = next(
            (
                v
                for v in tokens
                if v.startswith(("https://", "http://", "<http", "<@", "<:", "<a:"))
                or TwemojiConverter.is_unicode_emoji(v)
            ),
            None,
        )
        if media:
            tokens.remove(media)
            source = media
        if effect in studio.SECOND:
            opts["_skip"] = 0 if source else 1
        if (
            not source
            and effect not in studio.POSITIONAL
            and effect not in studio.COORDS
            and tokens
        ):
            source = tokens.pop(0)
    if tokens:
        if effect in studio.POSITIONAL:
            opts[studio.POSITIONAL[effect]] = " ".join(tokens)
        elif effect in studio.SECOND and len(tokens) == 1:
            opts["second"] = tokens[0]
        elif effect in studio.COORDS and len(tokens) <= len(studio.COORDS[effect]):
            opts.update(zip(studio.COORDS[effect], tokens))
        else:
            raise commands.BadArgument(f"Unknown argument for {effect}: {tokens[0]}")
    return source, opts


def _pipeline_segment_name(value: str) -> str | None:
    normalized = value.casefold()
    normalized = PIPELINE_EFFECT_ALIASES.get(normalized, normalized)
    if normalized in PIPELINE_EFFECTS:
        return normalized
    return None


def _prepare_sound_effect_options(
    options: dict[str, Any],
    *,
    rng: random_module.Random | random_module.SystemRandom | None = None,
) -> dict[str, Any]:
    prepared = options.copy()
    if prepared.pop("norandom", False):
        prepared["random_time"] = False
    if prepared.pop("fullrandom", False):
        generator = rng or random_module.SystemRandom()
        prepared["pitch"] = round(generator.uniform(-12, 12), 2)
        prepared["speed"] = round(generator.uniform(0.5, 2), 2)
    return prepared


def _extract_sound_effect_selector(
    media: str,
    selector: str,
) -> tuple[str, str]:
    """Accept the sound ID/name before or after the primary media argument."""
    if selector.casefold() not in {"", "random", "rand"}:
        return media, selector
    try:
        tokens = shlex.split(media)
    except ValueError as error:
        raise commands.BadArgument(
            "The sound-effect arguments contain an unmatched quote."
        ) from error

    for index in range(len(tokens)):
        candidate = tokens[index]
        try:
            selected = find_audio_effect(candidate)
        except ValueError:
            continue
        del tokens[index]
        return " ".join(tokens), str(selected.id)
    return media, selector or "random"


def _select_pipeline_sound_effect(
    selector: str,
    used_ids: set[int],
) -> AudioEffect:
    if selector.casefold() in {"", "random", "rand"}:
        available = [
            effect for effect in audio_effect_catalog() if effect.id not in used_ids
        ]
        if not available:
            available = list(audio_effect_catalog())
        return random_module.SystemRandom().choice(available)
    return find_audio_effect(selector)


def _parse_effect_pipeline(
    argument: str,
) -> tuple[str, list[tuple[str, dict[str, Any]]], list[str]]:
    try:
        tokens = _split_effect_arguments(argument)
    except ValueError as error:
        raise commands.BadArgument(
            "The effect pipeline contains an unmatched quote."
        ) from error

    source_tokens: list[str] = []
    segments: list[tuple[str, list[str], dict[str, Any]]] = []
    current: tuple[str, list[str], dict[str, Any]] | None = None
    index = 0
    while index < len(tokens):
        token = tokens[index]
        # A value such as "freeze" in -method freeze isn't a new effect.
        if current is not None and current[1] and current[1][-1].startswith("-"):
            previous = current[1][-1].lstrip("-").casefold()
            if any(
                previous in (key, *aliases)
                for key, (aliases, _, _) in PIPELINE_EFFECTS[current[0]][1].items()
            ):
                current[1].append(token)
                index += 1
                continue
        if (
            current is not None
            and current[0] == "overlayflag"
            and token.casefold() == "rainbow"
            and not current[1]
        ):
            current[1].append(token)
            index += 1
            continue
        repeat = PIPELINE_REPEAT_RE.fullmatch(token)
        if repeat is not None and current is not None:
            current[2]["__repeat__"] = int(repeat.group("count"))
            index += 1
            continue
        if (
            current is not None
            and current[0] == "soundeffect"
            and token.casefold() in {"random", "rand"}
        ):
            current[1].append(token)
            index += 1
            continue
        if (
            current is not None
            and current[0] == "overlay"
            and token.casefold()
            in {"random", "rand", *OVERLAY_SOURCE_KIND_ALIASES.keys()}
        ):
            current[1].append(token)
            if token.casefold() in {"random", "rand"} and (
                index + 1 < len(tokens)
                and tokens[index + 1].casefold() in OVERLAY_SOURCE_KIND_ALIASES
            ):
                current[1].append(tokens[index + 1])
                index += 1
            if (
                index + 1 < len(tokens)
                and not tokens[index + 1].startswith("-")
                and _pipeline_segment_name(tokens[index + 1]) is None
                and not any(
                    key[0] == tokens[index + 1].casefold()
                    for key in PIPELINE_QUALIFIED_EFFECTS
                )
            ):
                current[1].append(tokens[index + 1])
                index += 1
            index += 1
            continue
        if (
            current is not None
            and (
                current[0] in {"caption", "meme", "typewriter"}
                or studio.POSITIONAL.get(current[0]) == "text"
            )
            and (
                token.casefold() in {"text", *studio.GENERATORS}
                or current[0] == "recaption"
                and token.casefold() == "caption"
            )
        ):
            # A generator can only be first; its name later in a caption
            # is ordinary prose. Likewise for "recaption another caption".
            current[1].append(token)
            index += 1
            continue

        qualified: tuple[str, dict[str, Any]] | None = None
        if (
            not token.startswith("-")
            and index + 2 < len(tokens)
            and not tokens[index + 1].startswith("-")
            and not tokens[index + 2].startswith("-")
        ):
            qualified = PIPELINE_TRIPLE_EFFECTS.get(
                (
                    token.casefold(),
                    tokens[index + 1].casefold(),
                    tokens[index + 2].casefold(),
                )
            )
            if qualified is not None:
                effect, defaults = qualified
                current = (effect, [], defaults.copy())
                segments.append(current)
                index += 3
                continue
        if (
            not token.startswith("-")
            and index + 1 < len(tokens)
            and not tokens[index + 1].startswith("-")
        ):
            qualified = PIPELINE_QUALIFIED_EFFECTS.get(
                (token.casefold(), tokens[index + 1].casefold())
            )
        if qualified is not None:
            effect, defaults = qualified
            current = (effect, [], defaults.copy())
            segments.append(current)
            index += 2
            continue

        repeat_suffix = (
            PIPELINE_EFFECT_REPEAT_RE.fullmatch(token)
            if not token.startswith("-")
            else None
        )
        effect_token = repeat_suffix.group("effect") if repeat_suffix else token
        effect = (
            _pipeline_segment_name(effect_token)
            if not effect_token.startswith("-")
            else None
        )
        if effect is not None:
            defaults: dict[str, Any] = {}
            if repeat_suffix is not None:
                defaults["__repeat__"] = int(repeat_suffix.group("count"))
            current = (effect, [], defaults)
            segments.append(current)
        elif current is None:
            source_tokens.append(token)
        else:
            current[1].append(token)
        index += 1

    if not segments:
        raise commands.BadArgument(
            "Add at least one supported effect after the media input."
        )
    parsed: list[tuple[str, dict[str, Any]]] = []
    skipped: list[str] = []
    for effect, effect_tokens, qualified_defaults in segments:
        if effect in PIPELINE_DISALLOWED_EFFECTS:
            raise commands.BadArgument(
                f"`{effect}` cannot be used inside `run` or `random`. "
                f"Use `fish {effect}` by itself instead."
            )
        repeat_count = int(qualified_defaults.pop("__repeat__", 1))
        if not 1 <= repeat_count <= MAX_PIPELINE_EFFECTS:
            raise commands.BadArgument(
                f"Effect repetition must be between 1 and {MAX_PIPELINE_EFFECTS}."
            )
        effect_argument = " ".join(shlex.quote(token) for token in effect_tokens)
        effect, effect_argument = studio.variant(effect, effect_argument)
        if effect in STUDIO_FLAGS and (
            effect not in studio.LEGACY
            or qualified_defaults.get("animate")
            or studio.ramp_requested(effect_argument)
        ):
            _, options = _studio_arguments(effect, effect_argument, direct=False)
            remainder = ""
        elif effect == "meme":
            # Meme text is positional and has a special trailing scale flag;
            # parse it separately from the generic effect flags.  Media is
            # already selected by the pipeline source, so every token here is
            # caption text.
            _, options = _parse_meme_argument(
                effect_argument,
                allow_media=False,
            )
            remainder = ""
        else:
            _, values, switches = PIPELINE_EFFECTS[effect]
            remainder, options = _parse_effect_flags(
                effect_argument,
                values=values,
                switches=switches,
            )
        if effect in POSITIONAL and remainder:
            options[POSITIONAL[effect]] = remainder
            remainder = ""
        elif effect in {"dvd", "slideshow", "morph"} and remainder:
            options["second"] = remainder
            remainder = ""
        elif effect == "overlayflag" and remainder:
            positional_media, positional_flag = _positional_flag(remainder)
            if positional_flag is not None and not positional_media:
                options["flag"] = positional_flag
                remainder = ""
        elif effect == "overlay":
            qualified_overlay = str(qualified_defaults.pop("overlay", "")).strip()
            if options["overlay"]:
                pass
            elif qualified_overlay:
                options["overlay"] = " ".join(
                    part for part in (qualified_overlay, remainder) if part
                )
            else:
                options["overlay"] = remainder or "random"
            remainder = ""
        elif effect in {"caption", "text"} and remainder and not options["text"]:
            options["text"] = remainder
            remainder = ""
        elif effect == "zoom" and remainder.casefold() in {"forever", "infinite"}:
            options["forever"] = True
            remainder = ""
        elif effect == "zoom" and remainder:
            try:
                options["amount"] = float(remainder)
                remainder = ""
            except ValueError:
                pass
        elif effect == "speed" and remainder:
            try:
                options["speed"] = float(remainder)
                remainder = ""
            except ValueError:
                pass
        elif effect == "resize" and RESIZE_DIMENSIONS_RE.fullmatch(remainder):
            options["size"] = remainder
            remainder = ""
        elif effect == "soundeffect" and remainder:
            if remainder.casefold() in {"random", "rand"}:
                options["effect"] = "random"
                remainder = ""
            else:
                try:
                    selected = find_audio_effect(remainder)
                except ValueError:
                    pass
                else:
                    options["effect"] = str(selected.id)
                    remainder = ""
        if remainder:
            skipped.append(f"{effect} (unrecognized argument: {remainder})")
            continue
        options.update(qualified_defaults)
        if effect == "soundeffect":
            options = _prepare_sound_effect_options(options)
        parsed.extend((effect, options.copy()) for _ in range(repeat_count))
        if len(parsed) > MAX_PIPELINE_EFFECTS:
            raise commands.BadArgument(
                "The expanded effect pipeline can contain up to "
                f"{MAX_PIPELINE_EFFECTS} steps."
            )
    if any(effect == "frames" for effect, _ in parsed[:-1]):
        raise commands.BadArgument("Put frames last: it exports a ZIP, not an image.")
    if any(effect == "asciiimage" for effect, _ in parsed[:-1]):
        raise commands.BadArgument("Put ascii image last: it exports text.")
    if any(studio.generator(effect, opts) for effect, opts in parsed[1:]):
        raise commands.BadArgument("Put the text generator or word cloud first.")
    return " ".join(source_tokens), parsed, skipped


COUNTRY_FLAG_ALIASES = {
    re.sub(r"[^a-z0-9]", "", str(getattr(country, "name")).casefold()): str(
        getattr(country, "alpha_2")
    ).lower()
    for country in pycountry.countries
}
COUNTRY_FLAG_ALIASES.update(
    {
        "antigua": "ag",
        "bosnia": "ba",
        "brunei": "bn",
        "capeverde": "cv",
        "drcongo": "cd",
        "easttimor": "tl",
        "ivorycoast": "ci",
        "kosovo": "xk",
        "macau": "mo",
        "micronesia": "fm",
        "saintkitts": "kn",
        "saintvincent": "vc",
        "saotome": "st",
        "trinidad": "tt",
        "turkey": "tr",
        "uae": "ae",
        "usa": "us",
        "unitedstates": "us",
        "unitedstatesofamerica": "us",
        "america": "us",
        "uk": "gb",
        "unitedkingdom": "gb",
        "england": "gb-eng",
        "scotland": "gb-sct",
        "wales": "gb-wls",
        "southkorea": "kr",
        "northkorea": "kp",
        "russia": "ru",
        "vatican": "va",
        "vaticancity": "va",
        "palestine": "ps",
        "taiwan": "tw",
    }
)
RESTRICTED_FLAG_USER_ID = 766953372309127168


def _country_flag_code(flag: str) -> str | None:
    normalized = re.sub(r"[^a-z0-9]", "", flag.casefold())
    alias = COUNTRY_FLAG_ALIASES.get(normalized)
    if alias is not None:
        return alias
    if re.fullmatch(r"[a-z]{2}", normalized):
        return normalized
    try:
        country = pycountry.countries.lookup(flag.strip())
    except LookupError:
        return None
    code = str(getattr(country, "alpha_2", "")).casefold()
    return code if re.fullmatch(r"[a-z]{2}", code) else None


def _restricted_flag_media(source: str, media_url: str) -> bool:
    user_id = str(RESTRICTED_FLAG_USER_ID)
    normalized_source = source.strip()
    if re.fullmatch(rf"(?:<@!?)?{user_id}>?", normalized_source):
        return True
    path = urlsplit(media_url).path.casefold()
    return bool(
        re.search(rf"/avatars/{user_id}/", path)
        or re.search(rf"/guilds/\d+/users/{user_id}(?:/|$)", path)
    )


def _effect_name_from_qualified(qualified_name: str) -> str:
    qualified = qualified_name.casefold().split()
    leaf = qualified[-1]
    effect = PIPELINE_EFFECT_ALIASES.get(leaf, leaf)
    if "audio" in qualified:
        effect = {
            "reverse": "audioreverse",
            "reverb": "audioreverb",
            "extract": "extract",
            "replace": "audioreplace",
            "overlay": "audiooverlay",
            "sound-effect": "soundeffect",
            "destroy": "audiodestroy",
            "compress": "audiocompress",
            "channels-combine": "channelscombine",
            "pitch": "audiopitch",
            "underwater": "audiounderwater",
            "nightcore": "audionightcore",
            "deepvoice": "audiodeepvoice",
            "surround": "audiosurround",
            "echo": "audioecho",
        }.get(leaf, effect)
    elif "overlay" in qualified:
        effect = {
            "flag": "overlayflag",
            "image": "overlay",
            "video": "overlay",
        }.get(leaf, "overlay")
    elif "bass" in qualified:
        effect = {"boost": "bassboost", "lower": "basslower"}.get(leaf, effect)
    elif "fade" in qualified:
        effect = {"in": "fadein", "out": "fadeout"}.get(leaf, effect)
    elif "remove" in qualified:
        effect = {"bars": "removebars", "caption": "removecaption"}.get(
            leaf,
            effect,
        )
    elif "crop" in qualified:
        effect = "crop"
    elif "mirror" in qualified:
        effect = "mirror"
    return effect


def describe_text_numeric_ranges(command: Any) -> None:
    """Expose media flag ranges in prefix-command help text.

    Prefix commands use a single free-form argument, so their parser accepts
    timing flags without Discord exposing individual parameters. Keep those
    flags visible in help while describing their upper bound as the actual
    media length instead of the implementation safety cap.
    """
    if isinstance(command, commands.Group):
        return
    ranges = EFFECT_NUMERIC_BOUNDS.get(
        _effect_name_from_qualified(command.qualified_name),
        {},
    )
    if not ranges or not command.help:
        return

    extras = getattr(command, "extras", None)

    def range_description(name: str, minimum: float, maximum: float) -> str:
        if name in {"start", "stop", "at"}:
            return "0 to the media length"
        if name in {"source_start", "source_stop"}:
            return "0 to the source media length"
        if name == "duration":
            return "up to the media length, or 0 for the remaining media"
        return f"{_format_numeric(minimum)} to {_format_numeric(maximum)}"

    if isinstance(extras, dict):
        extras["flag_ranges"] = {
            name: range_description(name, minimum, maximum)
            for name, (minimum, maximum, _) in ranges.items()
        }
        usage = extras.get("usage")
        usage_flags = {
            token.casefold()
            for token in re.findall(r"(?<!\w)-[A-Za-z][\w-]*", usage or "")
        }
        if (
            isinstance(usage, str)
            and {"start", "stop"} <= ranges.keys()
            and "-start" not in usage_flags
            and "-stop" not in usage_flags
        ):
            extras["usage"] = f"{usage} [-start 0 -stop 0]"

    existing_lines = [
        line.rstrip()
        for line in command.help.splitlines()
        if not line.strip().startswith("-# Numeric limits:")
    ]
    existing_names = {
        line.strip()[2:].strip().split(None, 1)[0].casefold()
        for line in existing_lines
        if line.strip().startswith("-# -")
    }
    generated: list[str] = []
    for name, (minimum, maximum, _) in ranges.items():
        flag_name = f"-{name}"
        if flag_name.casefold() in existing_names:
            continue
        detail = range_description(name, minimum, maximum)
        generated.append(f"-# {flag_name} {detail}")
    if generated:
        command.help = "\n".join((*existing_lines, "", *generated)).rstrip()


def _positional_flag(media: str) -> tuple[str, str | None]:
    """Extract a trailing flag name from the text-only overlay syntax."""
    try:
        tokens = shlex.split(media)
    except ValueError:
        return media, None
    if not tokens:
        return media, None

    for start in range(len(tokens)):
        candidate = " ".join(tokens[start:])
        cleaned = re.sub(r"[ -]", "", candidate.casefold())
        if (
            cleaned in PRIDE_FLAGS
            or cleaned in {"pirate", "jollyroger", "skull"}
            or _country_flag_code(candidate)
        ):
            return " ".join(tokens[:start]), candidate
    return media, None


def _parse_overlay_text_argument(
    argument: str,
) -> tuple[str, str, dict[str, Any]]:
    media, options = _parse_effect_flags(
        argument,
        values={
            "overlay": (("second", "o"), str, ""),
            "opacity": (("alpha", "op"), float, 70.0),
            "scale": (("s",), float, 1.0),
            "size": (("dimensions", "dim"), str, ""),
            "position": (("pos", "p"), str, "center"),
            "x": (("left",), int, 0),
            "y": (("top",), int, 0),
            "start": (("from",), float, 0.0),
            "stop": (("end",), float, 0.0),
        },
        switches={
            "stretch": ("fill",),
            "extend": ("longer",),
            "no_audio": ("no-audio", "mute-audio"),
        },
    )
    overlay_source = str(options.pop("overlay", "")).strip()
    try:
        positional = shlex.split(media)
    except ValueError as error:
        raise commands.BadArgument(
            "The overlay arguments contain an unmatched quote."
        ) from error

    if overlay_source:
        if len(positional) > 1:
            raise commands.BadArgument(
                "Provide one background media item before `-overlay`."
            )
        source = positional[0] if positional else ""
        return source, overlay_source, options

    if len(positional) >= 2:
        candidate = " ".join(positional[1:])
        # Prefer the explicit source grammar (`user name`, `flag Germany`,
        # `image random`) over treating the second token as a bare URL.
        if _parse_overlay_selector(candidate) is not None:
            overlay_source = candidate
            positional = positional[:1]
        elif len(positional) > 2:
            raise commands.BadArgument(
                "Overlay accepts `<media> <user|media|emoji|image|video|flag> "
                "[name|random]`, or a second media URL. Provide one "
                "background and one overlay media item."
            )
    if len(positional) > 2:
        raise commands.BadArgument(
            "Overlay accepts a background and one overlay media item."
        )
    if not overlay_source and len(positional) >= 2:
        source, overlay_source = positional[:2]
        positional = positional[:1]
    if len(positional) > 1:
        raise commands.BadArgument(
            "Overlay accepts a background and one overlay media item."
        )
    source = positional[0] if positional else ""
    return source, overlay_source, options


def _studio_command(
    effect: str, *, name: str = "", parent: Any = None, aliases: tuple[str, ...] = ()
) -> Any:
    description, defaults = studio.SPECS[effect]

    async def callback(self: Images, ctx: Context, *, argument: str = "") -> None:
        if parent is not None and effect == "wordcloud" and not argument.strip():
            argument = str(ctx.author.id)
        await self._studio(ctx, effect, argument)

    callback.__name__ = f"studio_{effect}"
    callback.__qualname__ = f"Images.{callback.__name__}"
    callback.__doc__ = description
    if not name:
        name = studio.DIRECT.get(effect, effect)
        aliases = tuple(
            k for k, v in studio.ALIASES.items() if v == effect and k != name
        )
    fields = [] if effect in studio.GENERATORS else ["[media]"]
    positional = studio.POSITIONAL.get(effect)
    if positional:
        fields.append(f"[{positional}]")
    for key, (_, _, default) in STUDIO_FLAGS[effect].items():
        if key != positional:
            fields.append(f"[-{key} {default if default != '' else '<value>'}]")
    fields.extend(f"[-{key}]" for key in STUDIO_SWITCHES[effect])
    fields.append("[-fullrandom]")
    attrs = {"name": name, "aliases": aliases, "extras": {"usage": " ".join(fields)}}
    if parent is not None:
        return parent.command(**attrs)(callback)
    if effect in ("ascii", "wordcloud"):
        return commands.group(invoke_without_command=True, **attrs)(callback)
    return commands.command(**attrs)(callback)


class Images(Cog):
    """Image manipulation commands."""

    @staticmethod
    def _custom_emoji_values(bot: Any) -> list[Any]:
        source = getattr(bot, "custom_emojis", None)
        if source is None:
            return []
        values: list[Any] = []

        def collect(value: Any) -> None:
            if isinstance(value, Mapping):
                for nested in value.values():
                    collect(nested)
            elif isinstance(value, (list, tuple, set, frozenset)):
                for nested in value:
                    collect(nested)
            elif value is not None:
                values.append(value)

        if isinstance(source, Mapping):
            collect(source)
            return values
        for namespace in (source, type(source)):
            try:
                collect(vars(namespace))
            except TypeError:
                continue
        return values

    def _random_overlay_candidates(
        self,
        ctx: Context,
        kind: str,
    ) -> list[tuple[str, str, object]]:
        candidates: list[tuple[str, str, object]] = []
        seen: set[tuple[str, str]] = set()

        def add(candidate_kind: str, label: str, value: object) -> None:
            key = (candidate_kind, str(value))
            if key not in seen:
                seen.add(key)
                candidates.append((candidate_kind, label, value))

        if kind in {"all", "emoji"}:
            if ctx.guild is not None:
                for value in ctx.guild.emojis:
                    url = getattr(value, "url", None)
                    if url:
                        add("emoji", _random_overlay_label(value), str(url))

            for value in self._custom_emoji_values(ctx.bot):
                if isinstance(value, str):
                    if value.startswith(("http://", "https://")):
                        add("emoji", _random_overlay_label(value), value)
                        continue
                    for item in emoji_lib.emoji_list(value):
                        token = str(item["emoji"])
                        if TwemojiConverter.is_unicode_emoji(token):
                            add(
                                "emoji",
                                _random_overlay_label(token),
                                TwemojiConverter.png_url(token),
                            )
                    continue
                url = getattr(value, "url", None)
                if url:
                    add("emoji", _random_overlay_label(value), str(url))
                    continue
                name = getattr(value, "name", None)
                if isinstance(name, str) and TwemojiConverter.is_unicode_emoji(name):
                    add(
                        "emoji",
                        _random_overlay_label(name),
                        TwemojiConverter.png_url(name),
                    )

            for token in _unicode_overlay_emojis():
                add(
                    "emoji",
                    _random_overlay_label(token),
                    TwemojiConverter.png_url(token),
                )

        if kind in {"all", "user"}:
            users: list[discord.abc.User]
            if ctx.guild is not None:
                users = list(ctx.guild.members)
            else:
                users = [ctx.author]
                if ctx.bot.user is not None:
                    users.append(ctx.bot.user)
            if not users:
                users = [ctx.author]
            for user in users:
                avatar = getattr(getattr(user, "display_avatar", None), "url", None)
                if avatar:
                    add(
                        "user",
                        str(getattr(user, "name", None) or user),
                        str(avatar),
                    )

        if kind in {"all", "image", "media"}:
            for asset in image_asset_catalog():
                add("image", asset.display_name, asset)
        if kind in {"all", "video", "media"}:
            for asset in video_asset_catalog():
                add("video", asset.display_name, asset)

        if kind in {"all", "flag"}:
            # Keep aliases out of the random pool so equivalent pride flags
            # do not crowd out country flags or the canonical names.
            pride_aliases = {"rainbow", "gay", "bi", "nb", "ace", "aro"}
            for name in PRIDE_FLAGS:
                if name not in pride_aliases:
                    add("flag", name, name)
            for country in pycountry.countries:
                name = str(getattr(country, "name", "")).strip()
                code = str(getattr(country, "alpha_2", "")).casefold()
                if name and re.fullmatch(r"[a-z]{2}", code):
                    add("flag", name, code)

        return candidates

    async def _approved_video_overlay(
        self,
        ctx: Context,
        selector: str | None,
    ) -> tuple[bytes, str]:
        """Load a random or selected approved community video attachment."""

        upload_id: int | None = None
        if selector:
            try:
                upload_id = int(selector)
            except ValueError as error:
                raise commands.BadArgument(
                    "Video overlays take a library ID, a media URL, or no ID for random."
                ) from error
            if upload_id < 1:
                raise commands.BadArgument("The video library ID must be positive.")

        if upload_id is None:
            approved_count = int(
                await self.bot.pool.fetchval(
                    "SELECT COUNT(*) FROM video_uploads WHERE status = 'approved'"
                )
                or 0
            )
            if not approved_count:
                raise commands.BadArgument("There are no approved overlay videos yet.")
            row = await self.bot.pool.fetchrow(
                "SELECT id, source_url, review_message_id FROM video_uploads "
                "WHERE status = 'approved' ORDER BY id OFFSET $1 LIMIT 1",
                random_module.SystemRandom().randrange(approved_count),
            )
            if row is None:
                row = await self.bot.pool.fetchrow(
                    "SELECT id, source_url, review_message_id FROM video_uploads "
                    "WHERE status = 'approved' ORDER BY id LIMIT 1"
                )
        else:
            row = await self.bot.pool.fetchrow(
                "SELECT id, source_url, review_message_id FROM video_uploads "
                "WHERE id = $1 AND status = 'approved'",
                upload_id,
            )
        if row is None:
            raise commands.BadArgument(
                "That video does not exist or has not been approved."
            )

        resolved_id = int(row["id"])
        source_url = str(row["source_url"])
        review_message_id = row["review_message_id"]
        video_commands = self.bot.get_cog("Fun")
        refresh = getattr(video_commands, "_current_video_url", None)
        if callable(refresh):
            source_url = await cast(
                Any,
                refresh(
                    upload_id=resolved_id,
                    source_url=source_url,
                    review_message_id=(
                        int(review_message_id)
                        if review_message_id is not None
                        else None
                    ),
                ),
            )
        source_url = await refresh_discord_attachment_url(self.bot, source_url)
        result = await fetch_public_bytes(
            ctx.session,
            source_url,
            max_bytes=50 * 1024 * 1024,
            allowed_content_prefixes=("video/", "image/"),
            allowed_hosts=(
                "cdn.discord.com",
                "cdn.discordapp.com",
                "cdn.discordapp.net",
                "media.discordapp.net",
            ),
        )
        return result.data, f"video: {resolved_id}"

    async def _random_overlay_data(
        self,
        ctx: Context,
        source: str,
    ) -> tuple[bytes, str]:
        parsed = _parse_overlay_selector(source)
        if parsed is None:
            raise commands.BadArgument("That is not a valid overlay source.")
        kind, selector = parsed

        if kind == "video":
            if selector and _looks_like_url(selector):
                media_url = await self._resolve_effect_media(
                    ctx,
                    selector,
                    scan_messages=False,
                )
                return await self._fetch_effect_media(ctx, media_url), (
                    f"video: {selector}"
                )
            return await self._approved_video_overlay(ctx, selector)

        if kind == "image" and selector and _looks_like_url(selector):
            media_url = await self._resolve_effect_media(
                ctx,
                selector,
                scan_messages=False,
            )
            return await self._fetch_effect_media(ctx, media_url), (
                f"image: {selector}"
            )

        # `media <url>` is an explicit media source, while `media random`
        # shares the bundled image/video pool below.
        if kind == "media" and selector:
            try:
                media_url = await self._resolve_effect_media(
                    ctx,
                    selector,
                    scan_messages=False,
                )
                return await self._fetch_effect_media(ctx, media_url), (
                    f"media: {selector}"
                )
            except commands.BadArgument as error:
                raise commands.BadArgument(
                    "That media overlay could not be loaded."
                ) from error

        rng = random_module.SystemRandom()
        if kind == "all":
            candidate_pools = {
                candidate_kind: self._random_overlay_candidates(ctx, candidate_kind)
                for candidate_kind in ("emoji", "user", "image", "flag")
            }
            pool = getattr(getattr(self, "bot", None), "pool", None)
            approved_count = 0
            if pool is not None:
                approved_count = int(
                    await pool.fetchval(
                        "SELECT COUNT(*) FROM video_uploads WHERE status = 'approved'"
                    )
                    or 0
                )
            if approved_count:
                candidate_pools["video"] = [("video-library", "random", None)]
            available_kinds = [
                candidate_kind
                for candidate_kind, pool in candidate_pools.items()
                if pool
            ]
            if not available_kinds:
                raise commands.BadArgument("No random overlay sources are available.")
            kind = rng.choice(available_kinds)
            candidates = candidate_pools[kind]
        else:
            candidates = self._random_overlay_candidates(ctx, kind)

        if kind == "video":
            return await self._approved_video_overlay(ctx, selector)

        if selector and kind == "flag":
            # Resolve named countries and two-letter codes directly so aliases
            # such as `uk` and multi-word names do not depend on candidate
            # labels being present in the random pool.
            data = await self._flag_data(ctx, selector)
            return data, f"flag: {selector}"

        if selector and kind == "user":
            # User selectors can be a username, display name, mention, or ID.
            query = selector.strip().casefold()
            if query.startswith("@") and not query.startswith("<@"):
                query = query[1:]
            query_id = re.fullmatch(r"<@!?(\d+)>|(\d+)", query)
            wanted_id = (
                next((group for group in query_id.groups() if group), None)
                if query_id
                else None
            )
            users: list[discord.abc.User]
            if ctx.guild is not None:
                users = list(ctx.guild.members)
            else:
                users = [ctx.author]
                if ctx.bot.user is not None:
                    users.append(ctx.bot.user)
            selected_user = next(
                (
                    user
                    for user in users
                    if (
                        (wanted_id is not None and str(user.id) == wanted_id)
                        or str(getattr(user, "name", "")).casefold() == query
                        or str(getattr(user, "display_name", "")).casefold() == query
                        or str(getattr(user, "global_name", "")).casefold() == query
                    )
                ),
                None,
            )
            if selected_user is None:
                raise commands.BadArgument(
                    f"No user named `{selector}` is available for an overlay."
                )
            avatar = getattr(
                getattr(selected_user, "display_avatar", None),
                "url",
                None,
            )
            if not avatar:
                raise commands.BadArgument("That user does not have an avatar.")
            candidates = [
                (
                    "user",
                    str(getattr(selected_user, "name", None) or selected_user),
                    str(avatar),
                )
            ]
        elif selector:
            requested_image_id = (
                int(selector) if kind == "image" and selector.isdecimal() else None
            )
            normalized_query = selector.casefold().strip()
            query_labels = {
                normalized_query,
                _random_overlay_label(selector).casefold(),
            }
            compact_queries = {
                re.sub(r"[^a-z0-9]+", "", wanted) for wanted in query_labels
            }

            def matches(candidate: tuple[str, str, object]) -> bool:
                candidate_kind, label, value = candidate
                if requested_image_id is not None:
                    return (
                        isinstance(value, ImageAsset) and value.id == requested_image_id
                    )
                values = [label, str(value)]
                if candidate_kind in {"image", "video"}:
                    for attribute in ("name", "display_name", "category"):
                        attribute_value = getattr(value, attribute, None)
                        if attribute_value:
                            values.append(str(attribute_value))
                for candidate_value in values:
                    folded = candidate_value.casefold().strip()
                    if folded in query_labels:
                        return True
                    if re.sub(r"[^a-z0-9]+", "", folded) in compact_queries:
                        return True
                return False

            candidates = [candidate for candidate in candidates if matches(candidate)]
            if not candidates:
                raise commands.BadArgument(
                    f"No {kind} overlay named `{selector}` is available."
                )
        if not candidates:
            raise commands.BadArgument(f"No random {kind} overlays are available.")

        last_error: Exception | None = None
        for _ in range(min(12, max(1, len(candidates)))):
            candidate_kind, label, value = rng.choice(candidates)
            try:
                if candidate_kind == "video-library":
                    return await self._approved_video_overlay(ctx, None)
                if candidate_kind in {"image", "video"}:
                    assert isinstance(value, (ImageAsset, VideoAsset))
                    if value.path.stat().st_size > 10 * 1024 * 1024:
                        raise commands.BadArgument("The bundled asset was too large.")
                    data = await asyncio.to_thread(value.path.read_bytes)
                elif candidate_kind == "flag":
                    data = await self._flag_data(ctx, str(value))
                else:
                    response = await fetch_public_bytes(
                        ctx.session,
                        str(value),
                        max_bytes=10 * 1024 * 1024,
                        allowed_content_prefixes=("image/",),
                        allowed_hosts=(
                            "cdn.discord.com",
                            "cdn.discordapp.com",
                            "cdn.discordapp.net",
                            "media.discordapp.net",
                            "raw.githubusercontent.com",
                        ),
                    )
                    data = response.data
                return data, f"{candidate_kind}: {label}"
            except Exception as error:
                last_error = error
        raise commands.BadArgument(
            "A random overlay source could not be fetched."
        ) from last_error

    async def _convert_effect_source(
        self,
        ctx: Context,
        source: str,
        *,
        include_message_media: bool = True,
        gif_only: bool = False,
    ) -> str:
        try:
            converter = MediaConverter(gif_limit=50 * 1024 * 1024 if gif_only else None)
            return await converter.convert(
                ctx,
                source,
                include_message_media=include_message_media,
            )
        except commands.BadArgument:
            if source and is_downloadable_media_page(source):
                return source
            raise

    async def _resolve_effect_media(
        self,
        ctx: Context,
        source: str = "",
        attachment: discord.Attachment | None = None,
        *,
        attachment_index: int = 0,
        scan_messages: bool = True,
        gif_only: bool = False,
    ) -> str:
        if attachment is not None:
            return attachment.url
        if source:
            try:
                return await self._convert_effect_source(
                    ctx,
                    source,
                    include_message_media=False,
                    gif_only=gif_only,
                )
            except commands.BadArgument as error:
                if is_downloadable_media_page(source):
                    return source
                raise commands.BadArgument(
                    "That media URL is not supported."
                ) from error
        attachments = [
            a
            for a in ctx.message.attachments
            if not a.filename.lower().endswith(".cube")
        ]
        if len(attachments) > attachment_index:
            candidate = MediaConverter._attachment_url(attachments[attachment_index])
            if candidate:
                return candidate
        if scan_messages:
            try:
                return await self._convert_effect_source(ctx, "", gif_only=gif_only)
            except commands.BadArgument as error:
                raise commands.BadArgument(
                    "No media found. Attach a file, reply to media, or provide a URL."
                ) from error
        raise commands.BadArgument("A second media file or URL is required.")

    async def _fetch_effect_media(self, ctx: Context, url: str) -> bytes:
        if is_downloadable_media_page(url) or media_site(url) in {
            "direct",
            "catbox",
            "litterbox",
            "imgur",
            "gyazo",
            "giphy",
        }:
            try:
                data, _ = await Downloader(
                    ctx,
                    url,
                    format="mp4",
                    hidden=True,
                ).download_for_processing(timeout=MEDIA_EFFECT_TIMEOUT)
            except DownloadError as error:
                raise commands.BadArgument(str(error)) from error
            return data
        url = await refresh_discord_attachment_url(self.bot, url)
        result = await fetch_public_bytes(
            ctx.session,
            url,
            max_bytes=50 * 1024 * 1024,
            allowed_content_prefixes=("image/", "video/", "audio/"),
        )
        return result.data

    async def _send_effect_result(
        self,
        ctx: Context,
        result: EffectResult,
        *,
        started: float,
        note: str = "",
        original_size: int | None = None,
    ) -> None:
        try:
            await send_effect_result(
                self.bot,
                ctx,
                result,
                started=started,
                note=note,
                original_size=original_size,
            )
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error

    @media_effect_timeout
    async def _average_colors_effect(
        self,
        ctx: Context,
        *,
        source: str = "",
        attachment: discord.Attachment | None = None,
        count: int = 6,
    ) -> None:
        if not 1 <= count <= 12:
            raise commands.BadArgument("Choose between 1 and 12 colors.")
        media_url = await self._resolve_effect_media(ctx, source, attachment)
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            media_data = await self._fetch_effect_media(ctx, media_url)
            try:
                if _source_prefers_gif(media_url) and not media_data.startswith(b"GIF"):
                    media_data = await still_frame(media_data)
                palette, colors = await render_average_colors(media_data, count)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
        await ctx.send(
            view=PaletteView(ctx, colors, palette.filename),
            file=discord.File(BytesIO(palette.data), filename=palette.filename),
            reference=ctx.message.to_reference(fail_if_not_exists=False),
        )

    async def _send_effect_results(
        self,
        ctx: Context,
        results: list[EffectResult],
        *,
        started: float,
    ) -> None:
        try:
            await send_effect_results(
                self.bot,
                ctx,
                results,
                started=started,
            )
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error

    async def _resolve_meme_mentions(self, ctx: Context, text: str) -> str:
        """Render Discord user mentions as readable ``@display names``.

        Mentions are part of the meme caption rather than a Discord mention
        in the generated image.  Resolve users from the message/guild/bot
        caches first and only fetch a user when no cached object is available;
        if the account cannot be resolved, retain a readable ``@id`` token.
        """

        matches = list(_MEME_USER_MENTION_RE.finditer(text))
        if not matches:
            return text

        cached_mentions: dict[int, Any] = {}
        for mention in getattr(getattr(ctx, "message", None), "mentions", ()) or ():
            try:
                cached_mentions[int(mention.id)] = mention
            except (AttributeError, TypeError, ValueError):
                continue

        replacements: dict[str, str] = {}
        for match in matches:
            raw = match.group(0)
            try:
                user_id = int(match.group(0).lstrip("<@! ").rstrip(">"))
            except ValueError:
                replacements[raw] = raw
                continue

            user = cached_mentions.get(user_id)
            guild = getattr(ctx, "guild", None)
            if user is None and guild is not None:
                get_member = getattr(guild, "get_member", None)
                if callable(get_member):
                    user = get_member(user_id)
            if user is None:
                get_user = getattr(self.bot, "get_user", None)
                if callable(get_user):
                    user = get_user(user_id)
            if user is None:
                fetch_user = getattr(self.bot, "fetch_user", None)
                if callable(fetch_user):
                    try:
                        user = await cast(Callable[[int], Awaitable[Any]], fetch_user)(
                            user_id
                        )
                    except (discord.HTTPException, discord.NotFound):
                        user = None

            display_name = getattr(user, "display_name", None) if user else None
            if not isinstance(display_name, str) or not display_name.strip():
                display_name = getattr(user, "global_name", None) if user else None
            if not isinstance(display_name, str) or not display_name.strip():
                display_name = getattr(user, "name", None) if user else None
            replacements[raw] = (
                f"@{display_name.strip()}"
                if isinstance(display_name, str) and display_name.strip()
                else f"@{user_id}"
            )

        return _MEME_USER_MENTION_RE.sub(
            lambda match: replacements.get(match.group(0), match.group(0)),
            text,
        )

    @media_effect_timeout
    async def _apply_image_effect(
        self,
        ctx: Context,
        effect: str,
        *,
        source: str = "",
        attachment: discord.Attachment | None = None,
        second_source: str = "",
        second_attachment: discord.Attachment | None = None,
        note: str = "",
        **options: Any,
    ) -> None:
        media_url = await self._resolve_effect_media(ctx, source, attachment)
        flag_name = str(options.pop("_flag_name", "")).strip()
        if flag_name:
            self._validate_flag_media(flag_name, source, media_url)
        second_url = ""
        second_data: bytes | None = None
        random_overlay_label: str | None = None
        if (
            effect == "overlay"
            and not second_source
            and second_attachment is None
            and "overlay_data" not in options
        ):
            second_source = "random"
        if second_source or second_attachment is not None:
            if (
                second_attachment is None
                and _random_overlay_kind(second_source) is not None
            ):
                second_data, random_overlay_label = await self._random_overlay_data(
                    ctx,
                    second_source,
                )
            else:
                second_url = await self._resolve_effect_media(
                    ctx,
                    second_source,
                    second_attachment,
                    attachment_index=1,
                    scan_messages=False,
                )
        elif (
            effect == "overlay"
            and "overlay_data" not in options
            and len(ctx.message.attachments) > 1
        ):
            second_url = await self._resolve_effect_media(
                ctx,
                attachment_index=1,
                scan_messages=False,
            )

        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            media_data = await self._fetch_effect_media(ctx, media_url)
            try:
                media_probe = await probe_media(media_data)
            except ValueError:
                media_probe = None
            supplied_overlay_data = options.pop("overlay_data", None)
            if second_data is not None:
                supplied_overlay_data = second_data
            elif second_url:
                supplied_overlay_data = await self._fetch_effect_media(ctx, second_url)
            if effect == "overlay" and bool(options.pop("fullrandom", False)):
                _randomize_overlay_options(options, random_module.SystemRandom())
            options, adjustments = _normalize_effect_options(
                effect,
                options,
                media_duration=float(getattr(media_probe, "duration", 0.0)),
            )
            if effect == "meme":
                options["text"] = await self._resolve_meme_mentions(
                    ctx,
                    str(options.get("text", "")),
                )
                options["inline_images"] = await resolve_inline_images(
                    ctx.session,
                    [str(options.get("text", ""))],
                )
            renderer_options = _renderer_effect_options(effect, options)
            try:
                if effect == "overlay":
                    if not isinstance(supplied_overlay_data, bytes):
                        raise ValueError("A second image or video is required.")
                    result = await render_overlay_effect(
                        media_data,
                        supplied_overlay_data,
                        **renderer_options,
                    )
                else:
                    result = await render_image_effect(
                        media_data,
                        effect,
                        **renderer_options,
                    )
                if effect == "meme" or result.filename.endswith(
                    (".mp4", ".mov", ".webm")
                ):
                    result = await _finalize_pipeline_result(result, media_url)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
            random_note = (
                _random_overlay_note(random_overlay_label)
                if random_overlay_label is not None
                else ""
            )
            combined_note = " | ".join(
                part for part in (note, random_note, "; ".join(adjustments)) if part
            )
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note=combined_note,
            )

    @media_effect_timeout
    async def _apply_video_effect(
        self,
        ctx: Context,
        effect: str,
        *,
        source: str = "",
        attachment: discord.Attachment | None = None,
        second_source: str = "",
        second_attachment: discord.Attachment | None = None,
        second_data: bytes | None = None,
        note: str = "",
        **options: Any,
    ) -> None:
        media_url = await self._resolve_effect_media(ctx, source, attachment)
        second_url = ""
        random_overlay_label: str | None = None
        if second_source or second_attachment is not None:
            if (
                second_attachment is None
                and _random_overlay_kind(second_source) is not None
            ):
                second_data, random_overlay_label = await self._random_overlay_data(
                    ctx,
                    second_source,
                )
            else:
                second_url = await self._resolve_effect_media(
                    ctx,
                    second_source,
                    second_attachment,
                    attachment_index=1,
                    scan_messages=False,
                )
        elif (
            effect in {"overlay", "audioreplace", "audiooverlay"}
            and len(ctx.message.attachments) > 1
        ):
            second_url = await self._resolve_effect_media(
                ctx,
                attachment_index=1,
                scan_messages=False,
            )

        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            media_data = await self._fetch_effect_media(ctx, media_url)
            try:
                media_probe = await probe_media(media_data)
            except ValueError:
                media_probe = None
            if second_data is None and second_url:
                second_data = await self._fetch_effect_media(ctx, second_url)
            options, adjustments = _normalize_effect_options(
                effect,
                options,
                media_duration=float(getattr(media_probe, "duration", 0.0)),
            )
            renderer_options = _renderer_effect_options(effect, options)
            try:
                if effect == "overlay":
                    if not isinstance(second_data, bytes):
                        raise ValueError("A second image or video is required.")
                    result = await render_overlay_effect(
                        media_data,
                        second_data,
                        **renderer_options,
                    )
                else:
                    result = await render_video_effect(
                        media_data,
                        effect,
                        second_data=second_data,
                        **renderer_options,
                    )
                if result.filename.endswith((".mp4", ".mov", ".webm")):
                    result = await _finalize_pipeline_result(result, media_url)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
            random_note = (
                _random_overlay_note(random_overlay_label)
                if random_overlay_label is not None
                else ""
            )
            combined_note = " | ".join(
                part for part in (note, random_note, "; ".join(adjustments)) if part
            )
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note=combined_note,
            )

    @media_effect_timeout
    async def _apply_text_effect(
        self,
        ctx: Context,
        *,
        source: str = "",
        attachment: discord.Attachment | None = None,
        **options: Any,
    ) -> None:
        text = str(options.get("text", "")).strip()
        if not text:
            raise commands.BadArgument('Add text with `-text "your text"`.')
        media_url = await self._resolve_effect_media(ctx, source, attachment)
        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            media_data = await self._fetch_effect_media(ctx, media_url)
            options["inline_images"] = await resolve_inline_images(ctx.session, [text])
            options, adjustments = _normalize_effect_options("text", options)
            try:
                result = await render_text_effect(media_data, **options)
                result = await _finalize_pipeline_result(result, media_url)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note="; ".join(adjustments),
            )

    @media_effect_timeout
    async def _apply_combine_effect(
        self,
        ctx: Context,
        *,
        source: str = "",
        second_source: str = "",
        attachment: discord.Attachment | None = None,
        second_attachment: discord.Attachment | None = None,
        **options: Any,
    ) -> None:
        first_url = await self._resolve_effect_media(ctx, source, attachment)
        if not second_source and second_attachment is None:
            if len(ctx.message.attachments) > 1:
                second_attachment = ctx.message.attachments[1]
            else:
                raise commands.BadArgument(
                    "Add a second User/Emoji/Media URL with `-second`, or attach "
                    "two files."
                )
        second_url = await self._resolve_effect_media(
            ctx,
            second_source,
            second_attachment,
            attachment_index=1,
            scan_messages=False,
        )
        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            first_data, second_data = await asyncio.gather(
                self._fetch_effect_media(ctx, first_url),
                self._fetch_effect_media(ctx, second_url),
            )
            options, adjustments = _normalize_effect_options("combine", options)
            try:
                result = await render_combine_effect(
                    first_data,
                    second_data,
                    **options,
                )
                result = await _finalize_pipeline_result(result, first_url)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note="; ".join(adjustments),
            )

    @media_effect_timeout
    async def _convert_effect(
        self,
        ctx: Context,
        output_format: str,
        *,
        source: str = "",
        attachments: list[discord.Attachment] | None = None,
    ) -> None:
        selected = list(attachments or [])
        if not selected:
            selected = list(ctx.message.attachments[:5])
        if len(selected) > 5:
            raise commands.BadArgument("You can convert up to 5 files at a time.")

        urls: list[str] = []
        if source:
            urls.append(await self._resolve_effect_media(ctx, source))
        for attachment in selected:
            candidate = MediaConverter._attachment_url(attachment)
            if candidate:
                urls.append(candidate)
        urls = list(dict.fromkeys(urls))[:5]
        if not urls:
            urls.append(await self._resolve_effect_media(ctx))

        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            results: list[EffectResult] = []
            for index, url in enumerate(urls, start=1):
                data = await self._fetch_effect_media(ctx, url)
                try:
                    results.append(
                        await convert_media(
                            data, output_format, index, gif_limit=upload_limit(ctx)
                        )
                    )
                except ValueError as error:
                    raise commands.BadArgument(
                        f"File {index} could not be converted: {error}"
                    ) from error
            await self._send_effect_results(ctx, results, started=started)

    async def _flag_data(self, ctx: Context, flag: str) -> bytes:
        local = make_flag_asset(flag)
        if local is not None:
            return local
        country = _country_flag_code(flag)
        if country is None:
            raise commands.BadArgument(
                "Unknown flag. Use a country name, two-letter country code, "
                "pride flag, or pirate."
            )
        try:
            response = await fetch_public_bytes(
                ctx.session,
                f"https://flagcdn.com/w640/{country}.png",
                max_bytes=2 * 1024 * 1024,
                allowed_content_prefixes=("image/",),
                allowed_hosts=("flagcdn.com",),
            )
        except commands.BadArgument as error:
            raise commands.BadArgument(
                "That country flag could not be found."
            ) from error
        return response.data

    @staticmethod
    def _validate_flag_media(flag: str, source: str, media_url: str) -> None:
        if _country_flag_code(flag) == "il" and _restricted_flag_media(
            source,
            media_url,
        ):
            raise commands.BadArgument("no")

    @media_effect_timeout
    async def _globe_effect(self, ctx: Context, *, argument: str = "") -> None:
        try:
            media_argument, speed, axis, rotation, clockwise = _parse_globe_input(
                argument
            )
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error

        normalized, adjustments = _normalize_effect_options(
            "globe",
            {"speed": speed, "rotation": rotation},
        )
        speed = float(normalized["speed"])
        rotation = float(normalized["rotation"])
        try:
            media_url = await self._convert_effect_source(
                ctx, media_argument, gif_only=True
            )
        except commands.BadArgument as error:
            raise commands.BadArgument(
                "No image found. Attach one, reply to an image, or provide a URL."
            ) from error

        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            started = time.monotonic()
            image_data = await self._fetch_effect_media(ctx, media_url)
            try:
                output = await make_globe(
                    image_data,
                    speed,
                    clockwise,
                    TEMP_MEDIA_MAX_BYTES,
                    axis=axis,
                    rotation=rotation,
                )
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error

            await self._send_effect_result(
                ctx,
                EffectResult(output.getvalue(), "globe.gif"),
                started=started,
                note="; ".join(adjustments),
            )

    @media_effect_timeout
    async def _spin3d_effect(self, ctx: Context, *, argument: str = "") -> None:
        try:
            media_argument, tilt, zoom, speed, clockwise = _parse_spin3d_input(argument)
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error

        normalized, adjustments = _normalize_effect_options(
            "spin3d",
            {"tilt": tilt, "zoom": zoom, "speed": speed},
        )
        tilt = float(normalized["tilt"])
        zoom = float(normalized["zoom"])
        speed = float(normalized["speed"])
        try:
            media_url = await self._convert_effect_source(
                ctx, media_argument, gif_only=True
            )
        except commands.BadArgument as error:
            raise commands.BadArgument(
                "No image found. Attach one, reply to an image, or provide a URL."
            ) from error

        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            started = time.monotonic()
            image_data = await self._fetch_effect_media(ctx, media_url)
            try:
                output = await make_spin3d(
                    image_data,
                    tilt,
                    zoom,
                    speed,
                    clockwise,
                    TEMP_MEDIA_MAX_BYTES,
                )
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error

            await self._send_effect_result(
                ctx,
                EffectResult(output.getvalue(), "spin3d.gif"),
                started=started,
                note="; ".join(adjustments),
            )

    @media_effect_timeout
    async def _caption_effect(
        self,
        ctx: Context,
        *,
        text: str = "",
        media: Optional[str] = None,
        user: Optional[discord.User] = None,
        attachment: Optional[discord.Attachment] = None,
    ):
        """Add a caption to a User/Emoji/Media URL."""

        image_url = ""
        caption_text = text

        if media:
            try:
                image_url = await self._convert_effect_source(
                    ctx, media, include_message_media=False
                )
            except commands.BadArgument as error:
                raise commands.BadArgument("Invalid media URL or emoji.") from error
        elif user is not None:
            image_url = user.display_avatar.url
        elif attachment is not None:
            image_url = attachment.url

        # A bare first word is ambiguous when a caption is supplied.  For
        # example, ``caption fish give ...`` can otherwise be interpreted as
        # the Fishie user's avatar.  When the command replies to a message,
        # prefer media from that message (including forwarded snapshots) and
        # keep the entire text as the caption.  Do this explicitly instead of
        # using ``MediaConverter.convert("")`` so a reply author's avatar is
        # never used as a silent fallback when the reply has no media.
        reference = getattr(getattr(ctx, "message", None), "reference", None)
        reply_checked = reference is not None and not image_url
        if reply_checked and reference is not None:
            replied = getattr(reference, "resolved", None)
            if replied is None and getattr(reference, "message_id", None):
                try:
                    replied = await ctx.fetch_message(reference.message_id)
                except discord.HTTPException:
                    replied = None
            if replied is not None:
                image_url = await MediaConverter().message_media(ctx, replied) or ""

        if not image_url:
            parts = text.split(" ", 1)
            first_token = parts[0].strip() if parts else ""
            explicit_source = bool(
                first_token
                and (
                    _looks_like_url(first_token)
                    or first_token.startswith(("<@", "<:", "<a:"))
                    or TwemojiConverter.is_unicode_emoji(first_token)
                )
            )
            # If a reply was supplied and its content had no media, do not
            # reinterpret an ordinary caption word as a Discord user's avatar.
            if len(parts) == 2 and (not reply_checked or explicit_source):
                try:
                    maybe_url = await self._convert_effect_source(
                        ctx, parts[0], include_message_media=False
                    )
                    image_url = maybe_url
                    caption_text = parts[1]
                except commands.BadArgument:
                    pass

            if not image_url:
                parts = text.split(" ", 2)
                if len(parts) >= 2 and (not reply_checked or explicit_source):
                    try:
                        maybe_url = await self._convert_effect_source(
                            ctx,
                            " ".join(parts[:2]),
                            include_message_media=False,
                        )
                        image_url = maybe_url
                        caption_text = " ".join(parts[2:])
                    except commands.BadArgument:
                        pass

        if not image_url and not reply_checked:
            try:
                image_url = await self._convert_effect_source(ctx, "")
            except commands.BadArgument as error:
                raise commands.BadArgument(
                    "No image or video found. Attach one, reply to media, or use a media URL."
                ) from error
        if not image_url:
            raise commands.BadArgument(
                "No image or video found. Attach one, reply to media, or use a media URL."
            )

        if len(caption_text) > 1000:
            raise commands.BadArgument("Captions are limited to 1,000 characters.")

        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            started = time.monotonic()
            img_data = await self._fetch_effect_media(ctx, image_url)
            inline_images = await resolve_inline_images(
                ctx.session,
                [caption_text],
            )
            buf, filename = await make_caption(
                img_data,
                caption_text,
                inline_images,
                force_gif=_source_prefers_gif(image_url),
            )

            if filename.endswith(".mp4"):
                buf.seek(0, 2)
                size = buf.tell()
                if size > 20 * 1024 * 1024:
                    buf.seek(0)
                    data = await _compress_video(buf.read())
                    buf = BytesIO(data)
                buf.seek(0)

            await self._send_effect_result(
                ctx,
                EffectResult(buf.read(), filename),
                started=started,
            )

    @media_effect_timeout
    async def _speed_effect(self, ctx: Context, *, input: str) -> None:
        media, options = _parse_effect_flags(
            input,
            values=PIPELINE_EFFECTS["speed"][1],
        )
        try:
            tokens = shlex.split(media)
        except ValueError as error:
            raise commands.BadArgument(
                "The speed arguments contain an unmatched quote."
            ) from error

        speed_val = float(options["speed"])
        numeric_index: int | None = None
        for candidate_index in (0, len(tokens) - 1):
            if not tokens or candidate_index < 0:
                continue
            candidate = tokens[candidate_index]
            if candidate.isdecimal() and len(candidate) >= 15:
                continue
            try:
                speed_val = float(candidate)
            except ValueError:
                continue
            numeric_index = candidate_index
            break
        if numeric_index is not None:
            tokens.pop(numeric_index)
        image_str = " ".join(tokens)

        normalized, adjustments = _normalize_effect_options(
            "speed",
            {
                "speed": speed_val,
                "start": options["start"],
                "stop": options["stop"],
            },
        )
        speed_val = float(normalized["speed"])
        start = float(normalized["start"])
        stop = float(normalized["stop"])
        try:
            _playback_factor(speed_val)
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error

        if image_str:
            try:
                image_str = await self._convert_effect_source(ctx, image_str)
            except commands.BadArgument as error:
                raise commands.BadArgument(
                    "That media URL, user, or emoji is not supported."
                ) from error
        else:
            try:
                image_str = await self._convert_effect_source(ctx, "")
            except commands.BadArgument:
                raise commands.BadArgument("No image, video, or audio found.")

        if not image_str or not isinstance(image_str, str):
            raise commands.BadArgument(
                "Could not resolve an image, video, or audio source."
            )
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            started = time.monotonic()
            img_data = await self._fetch_effect_media(ctx, image_str)
            try:
                probe = await probe_media(img_data)
                if probe.has_video:
                    result = EffectResult(
                        await _speed_video(
                            img_data,
                            speed_val,
                            start=start,
                            stop=stop,
                        ),
                        "speed.mp4",
                    )
                    result = await _finalize_pipeline_result(result, image_str)
                elif probe.has_audio:
                    result = EffectResult(
                        await _speed_audio(
                            img_data,
                            speed_val,
                            start=start,
                            stop=stop,
                        ),
                        "speed.mp3",
                        displayable=False,
                    )
                else:
                    raise ValueError("Speed requires video, GIF, or audio media.")
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error

            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note="; ".join(adjustments),
            )

    @commands.command(
        name="globe",
        aliases=("sphere3d", "imageglobe"),
        extras={"usage": "<media> [-speed 1 -axis y -rotation 0 -clockwise]"},
    )
    async def globe(self, ctx: Context, *, argument: str = "") -> None:
        """Wrap a User/Emoji/Media URL around a rotating globe.

        -# -speed        Change the rotation speed. Defaults to 1.
        -# -axis         Rotate around the x, y, or z axis. Defaults to y.
        -# -rotation     Set the starting rotation in degrees. Defaults to 0.
        -# -clockwise    Rotate clockwise instead of counterclockwise.
        """
        await self._globe_effect(ctx, argument=argument)

    @commands.command(
        name="spin3d",
        aliases=("spin3", "3dspin"),
        extras={"usage": "<media> [-tilt 15 -zoom 1.5 -speed 1 -clockwise]"},
    )
    async def spin3d(self, ctx: Context, *, argument: str = "") -> None:
        """Spin a User/Emoji/Media URL in 3D space.

        -# -tilt         Change the vertical tilt. Defaults to 15.
        -# -zoom         Change the media zoom. Defaults to 1.5.
        -# -speed        Change the rotation speed. Defaults to 1.
        -# -clockwise    Rotate clockwise instead of counterclockwise.
        """
        await self._spin3d_effect(ctx, argument=argument)

    @commands.command(
        name="caption",
        extras={"usage": "<text> [media]"},
    )
    async def caption(
        self,
        ctx: Context,
        *,
        text: str = "",
        media: Optional[str] = None,
        user: Optional[discord.User] = None,
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        """Add a caption to a User/Emoji/Media URL."""
        await self._caption_effect(
            ctx,
            text=text,
            media=media,
            user=user,
            attachment=attachment,
        )

    @commands.command(
        name="speed",
        extras={"usage": "<media> <speed> [-start 0 -stop 0]"},
    )
    async def speed(self, ctx: Context, *, input: str = "") -> None:
        """Change a User/Emoji/Media URL from -5 to -1 (slower) or 1 to 5 (faster)."""
        await self._speed_effect(ctx, input=input)

    @commands.command(
        name="invert",
        extras={"usage": "<media> [-preserve-transparency]"},
    )
    async def invert(self, ctx: Context, *, argument: str = "") -> None:
        """Invert the colors of a User/Emoji/Media URL.

        -# -preserve-transparency    Keep transparent backgrounds transparent.
        """
        if await self._studio_variant(ctx, "invert", argument):
            return
        media, options = _parse_effect_flags(
            argument,
            switches={
                "preserve_transparency": (
                    "preserve-transparency",
                    "preserve",
                    "transparent",
                    "keep-alpha",
                    "pt",
                )
            },
        )
        await self._apply_image_effect(ctx, "invert", source=media, **options)

    @commands.command(
        name="spin",
        extras={"usage": "<media> [-speed 1 -clockwise]"},
    )
    async def spin(self, ctx: Context, *, argument: str = "") -> None:
        """Rotate a User/Emoji/Media URL in a flat animated loop.

        -# -speed        Change the rotation speed. Defaults to 1.
        -# -clockwise    Rotate clockwise instead of counterclockwise.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"speed": (("s",), float, 1.0)},
            switches={"clockwise": ("c",)},
        )
        await self._apply_image_effect(ctx, "spin", source=media, **options)

    @commands.command(
        name="magik",
        extras={"usage": "<media> [-strength 20]"},
    )
    async def magik(self, ctx: Context, *, argument: str = "") -> None:
        """Distort a User/Emoji/Media URL with a liquid effect.

        -# -strength    Change the distortion strength. Defaults to 20.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"strength": (("amount", "s"), float, 20.0)},
        )
        await self._apply_image_effect(ctx, "magik", source=media, **options)

    @commands.command(
        name="amagik",
        aliases=("animatedmagik", "gmagik", "gifmagik"),
        extras={"usage": "<media> [-strength 20 -speed 1]"},
    )
    async def amagik(self, ctx: Context, *, argument: str = "") -> None:
        """Animate a liquid distortion over a User/Emoji/Media URL.

        -# -strength    Change the distortion strength. Defaults to 20.
        -# -speed       Change the animation speed. Defaults to 1.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "strength": (("amount",), float, 20.0),
                "speed": (("s",), float, 1.0),
            },
        )
        await self._apply_image_effect(ctx, "gifmagik", source=media, **options)

    @commands.command(
        name="flip",
        extras={"usage": "<media> [-horizontal | -vertical]"},
    )
    async def flip(self, ctx: Context, *, argument: str = "") -> None:
        """Flip a User/Emoji/Media URL horizontally or vertically.

        -# -horizontal    Flip the media horizontally. This is the default.
        -# -vertical      Flip the media vertically.
        """
        media, options = _parse_effect_flags(
            argument,
            switches={
                "vertical": ("v", "ver"),
                "horizontal": ("h", "hor"),
            },
        )
        direction = "vertical" if options["vertical"] else "horizontal"
        await self._apply_image_effect(
            ctx,
            "flip",
            source=media,
            direction=direction,
        )

    @commands.command(
        name="cube",
        extras={"usage": "<media> [-speed 1 -axis y -rotation 0 -clockwise]"},
    )
    async def cube(self, ctx: Context, *, argument: str = "") -> None:
        """Wrap a User/Emoji/Media URL around a rotating cube.

        -# -speed        Change the rotation speed. Defaults to 1.
        -# -axis         Rotate around the x, y, or z axis. Defaults to y.
        -# -rotation     Set the starting rotation in degrees. Defaults to 0.
        -# -clockwise    Rotate clockwise instead of counterclockwise.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "speed": (("s",), float, 1.0),
                "axis": (("a",), str, "y"),
                "rotation": (("rotate", "r"), float, 0.0),
            },
            switches={"clockwise": ("c",)},
        )
        await self._apply_image_effect(ctx, "cube", source=media, **options)

    @commands.command(
        name="pyramid",
        extras={"usage": "<media> [-speed 1 -axis y -rotation 0 -clockwise]"},
    )
    async def pyramid(self, ctx: Context, *, argument: str = "") -> None:
        """Wrap a User/Emoji/Media URL around a rotating pyramid.

        -# -speed        Change the rotation speed. Defaults to 1.
        -# -axis         Rotate around the x, y, or z axis. Defaults to y.
        -# -rotation     Set the starting rotation in degrees. Defaults to 0.
        -# -clockwise    Rotate clockwise instead of counterclockwise.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "speed": (("s",), float, 1.0),
                "axis": (("a",), str, "y"),
                "rotation": (("rotate", "r"), float, 0.0),
            },
            switches={"clockwise": ("c",)},
        )
        await self._apply_image_effect(ctx, "pyramid", source=media, **options)

    @commands.command(
        name="blur",
        extras={
            "usage": "<media> [-radius 5 -type gaussian|box|motion|pixel -position x,y -size 300x50 -shape square]"
        },
    )
    async def blur(self, ctx: Context, *, argument: str = "") -> None:
        """Blur a User/Emoji/Media URL.

        -# -radius    Change the blur strength. Defaults to 5.
        -# -type      Choose gaussian, box, motion or pixel.
        -# -size      Region width and height in pixels, e.g. 300x50.
        -# -position  Blur a region centered at x,y coordinates.
        -# -shape     Choose a square, circle, or triangle region.
        """
        if await self._studio_variant(ctx, "blur", argument):
            return
        media, options = _parse_effect_flags(
            argument,
            values=PIPELINE_EFFECTS["blur"][1],
        )
        await self._apply_image_effect(ctx, "blur", source=media, **options)

    @commands.command(
        name="deepfry",
        extras={"usage": "<media> [-intensity 1] [-preserve-transparency]"},
    )
    async def deepfry(self, ctx: Context, *, argument: str = "") -> None:
        """Deep-fry a User/Emoji/Media URL.

        -# -intensity                Change the effect intensity. Defaults to 1.
        -# -preserve-transparency    Keep transparent backgrounds transparent.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"intensity": (("amount", "i"), float, 1.0)},
            switches={
                "preserve_transparency": (
                    "preserve-transparency",
                    "preserve",
                    "transparent",
                    "keep-alpha",
                    "pt",
                )
            },
        )
        await self._apply_image_effect(ctx, "deepfry", source=media, **options)

    @commands.command(
        name="grayscale",
        aliases=("greyscale",),
        extras={"usage": "<media> [-preserve-transparency]"},
    )
    async def grayscale(self, ctx: Context, *, argument: str = "") -> None:
        """Convert a User/Emoji/Media URL to grayscale.

        -# -preserve-transparency    Keep transparent backgrounds transparent.
        """
        media, options = _parse_effect_flags(
            argument,
            switches={
                "preserve_transparency": (
                    "preserve-transparency",
                    "preserve",
                    "transparent",
                    "keep-alpha",
                    "pt",
                )
            },
        )
        await self._apply_image_effect(ctx, "grayscale", source=media, **options)

    @commands.command(
        name="jpeg",
        aliases=("needsmorejpeg",),
        extras={"usage": "<media> [-quality 8]"},
    )
    async def jpeg(self, ctx: Context, *, argument: str = "") -> None:
        """Make a User/Emoji/Media URL look heavily JPEG-compressed.

        -# -quality    Change the JPEG quality from 1 to 50. Defaults to 8.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"quality": (("q",), int, 8)},
        )
        await self._apply_image_effect(ctx, "jpeg", source=media, **options)

    @commands.command(
        name="swirl",
        extras={"usage": "<media> [-strength 180]"},
    )
    async def swirl(self, ctx: Context, *, argument: str = "") -> None:
        """Swirl a User/Emoji/Media URL.

        -# -strength    Change the swirl in degrees. Defaults to 180.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"strength": (("degrees", "s"), float, 180.0)},
        )
        await self._apply_image_effect(ctx, "swirl", source=media, **options)

    @commands.command(
        name="aswirl",
        aliases=("animatedswirl", "gifswirl", "gswirl"),
        extras={"usage": "<media> [-strength 180 -speed 1]"},
    )
    async def aswirl(self, ctx: Context, *, argument: str = "") -> None:
        """Wind up a swirling distortion across a User/Emoji/Media URL.

        -# -strength    Change the swirl in degrees. Defaults to 180.
        -# -speed       Change the animation speed. Defaults to 1.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "strength": (("degrees",), float, 180.0),
                "speed": (("s",), float, 1.0),
            },
        )
        await self._apply_image_effect(ctx, "gifswirl", source=media, **options)

    @commands.command(name="hallway", extras={"usage": "<media>"})
    async def hallway(self, ctx: Context, *, argument: str = "") -> None:
        """Animate a User/Emoji/Media URL into a hallway effect."""
        await self._parsed_effect(ctx, "hallway", argument)

    @commands.command(name="parallax", extras={"usage": "<media> [-speed 1]"})
    async def parallax(self, ctx: Context, *, argument: str = "") -> None:
        """Add a moving parallax effect to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx, "parallax", argument, values={"speed": (("s",), float, 1.0)}
        )

    @commands.command(
        name="huerotate",
        aliases=("hue", "hueshift"),
        extras={"usage": "<media> [-degrees 180]"},
    )
    async def huerotate(self, ctx: Context, *, argument: str = "") -> None:
        """Rotate the colors of a User/Emoji/Media URL.

        -# -degrees    Change the hue rotation. Defaults to 180.
        """
        if await self._studio_variant(ctx, "huerotate", argument):
            return
        await self._parsed_effect(
            ctx,
            "huerotate",
            argument,
            values={"degrees": (("angle", "d"), float, 180.0)},
        )

    @commands.command(name="zoom", extras={"usage": "<media> [amount|forever]"})
    async def zoom(self, ctx: Context, *, argument: str = "") -> None:
        """Zoom a User/Emoji/Media URL, or loop the zoom forever.

        -# -amount     Change the zoom factor. Defaults to 2.
        -# -forever    Keep the zoom looping back and forth.
        """
        if await self._studio_variant(ctx, "zoom", argument):
            return
        media, options = _parse_effect_flags(
            argument,
            values={"amount": (("factor", "z"), float, 2.0)},
            switches={"forever": ("infinite", "loop")},
        )
        lowered_media = media.casefold()
        if lowered_media in {"forever", "infinite"}:
            media = ""
            options["forever"] = True
        elif lowered_media.startswith(("forever ", "infinite ")):
            media = media.split(" ", 1)[1]
            options["forever"] = True
        elif lowered_media.endswith((" forever", " infinite")):
            media = media.rsplit(" ", 1)[0]
            options["forever"] = True
        else:
            parts = media.rsplit(" ", 1)
            if len(parts) == 2:
                try:
                    options["amount"] = float(parts[1])
                except ValueError:
                    pass
                else:
                    media = parts[0]
        await self._apply_image_effect(ctx, "zoom", source=media, **options)

    @commands.command(name="squishy", extras={"usage": "<media> [-amount 0.18]"})
    async def squishy(self, ctx: Context, *, argument: str = "") -> None:
        """Make a User/Emoji/Media URL pulse and squash."""
        if await self._studio_variant(ctx, "squishy", argument):
            return
        await self._parsed_effect(
            ctx,
            "squishy",
            argument,
            values={"amount": (("strength", "a"), float, 0.18)},
        )

    @commands.command(name="glitch", extras={"usage": "<media> [-amount 12]"})
    async def glitch(self, ctx: Context, *, argument: str = "") -> None:
        """Add a glitch effect to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx, "glitch", argument, values={"amount": (("strength", "a"), float, 12.0)}
        )

    @commands.command(name="tremble", extras={"usage": "<media> [-amount 8]"})
    async def tremble(self, ctx: Context, *, argument: str = "") -> None:
        """Make a User/Emoji/Media URL tremble."""
        await self._parsed_effect(
            ctx, "tremble", argument, values={"amount": (("strength", "a"), float, 8.0)}
        )

    @commands.command(name="quilt", extras={"usage": "<media> [-tiles 3]"})
    async def quilt(self, ctx: Context, *, argument: str = "") -> None:
        """Turn a User/Emoji/Media URL into a tiled quilt."""
        if await self._studio_variant(ctx, "quilt", argument):
            return
        await self._parsed_effect(
            ctx, "quilt", argument, values={"tiles": (("grid", "t"), int, 3)}
        )

    @commands.command(
        name="removebars",
        aliases=("remove-bars",),
        extras={"usage": "<media>"},
    )
    async def remove_bars(self, ctx: Context, *, argument: str = "") -> None:
        """Remove black bars from a User/Emoji/Media URL.

        Crops the whole media. Trim it first to process a specific section.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "removebars", source=media, **options)

    @commands.command(
        name="removecaption",
        aliases=("remove-caption",),
        extras={"usage": "<media>"},
    )
    async def remove_caption(self, ctx: Context, *, argument: str = "") -> None:
        """Remove caption bars from a User/Emoji/Media URL.

        Crops the whole media. Trim it first to process a specific section.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "removecaption", source=media, **options)

    @commands.group(name="remove", invoke_without_command=True)
    async def remove_group(self, ctx: Context) -> None:
        """Remove bars or captions from a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @remove_group.command(name="bars", extras={"usage": "<media>"})
    async def remove_group_bars(self, ctx: Context, *, argument: str = "") -> None:
        """Remove black bars from a User/Emoji/Media URL.

        Crops the whole media. Trim it first to process a specific section.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "removebars", source=media, **options)

    @remove_group.command(name="caption", extras={"usage": "<media>"})
    async def remove_group_caption(self, ctx: Context, *, argument: str = "") -> None:
        """Remove caption bars from a User/Emoji/Media URL.

        Crops the whole media. Trim it first to process a specific section.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "removecaption", source=media, **options)

    @remove_group.group(name="outro", invoke_without_command=True)
    async def remove_group_outro(self, ctx: Context) -> None:
        """Remove a recognized social-media outro from a video."""
        await ctx.send_help(ctx.command)

    @remove_group_outro.command(name="tiktok", extras={"usage": "<media>"})
    async def remove_group_outro_tiktok(
        self,
        ctx: Context,
        *,
        media: str = "",
    ) -> None:
        """Detect and remove a TikTok outro from a User/Emoji/Media URL."""
        await self._apply_video_effect(ctx, "removeoutrotiktok", source=media)

    @remove_group_outro.command(name="reels", extras={"usage": "<media>"})
    async def remove_group_outro_reels(
        self,
        ctx: Context,
        *,
        media: str = "",
    ) -> None:
        """Detect and remove a Reels outro from a User/Emoji/Media URL."""
        await self._apply_video_effect(ctx, "removeoutroreels", source=media)

    @commands.command(
        name="enlarge",
        aliases=("e",),
        extras={"usage": "<media> [-amount 2]"},
    )
    async def enlarge(self, ctx: Context, *, argument: str = "") -> None:
        """Enlarge a User/Emoji/Media URL with a preset scale."""
        await self._parsed_effect(
            ctx, "enlarge", argument, values={"amount": (("factor", "s"), float, 2.0)}
        )

    @commands.command(name="falsecolor", extras={"usage": "<media> [-start 0 -stop 0]"})
    async def falsecolor(self, ctx: Context, *, argument: str = "") -> None:
        """Apply a false-color palette to a User/Emoji/Media URL.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "falsecolor", source=media, **options)

    @commands.command(name="watercolor", extras={"usage": "<media> [-start 0 -stop 0]"})
    async def watercolor(self, ctx: Context, *, argument: str = "") -> None:
        """Give a User/Emoji/Media URL a watercolor look.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "watercolor", source=media, **options)

    @commands.command(
        name="oilpaint",
        aliases=("paint",),
        extras={"usage": "<media> [-start 0 -stop 0] [-animate] [-reverse] [-loop]"},
    )
    async def oilpaint(self, ctx: Context, *, argument: str = "") -> None:
        """Give a User/Emoji/Media URL an oil-paint look.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        if await self._studio_variant(ctx, "oilpaint", argument):
            return
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "oilpaint", source=media, **options)

    @commands.command(
        name="random", extras={"usage": "<media> [-start 0 -stop 0] [-fullrandom]"}
    )
    async def random_effect(self, ctx: Context, *, argument: str = "") -> None:
        """Apply a random compatible effect to a User/Emoji/Media URL.

        -# -fullrandom   Randomize the settings too, including generated animations.
        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        if media.casefold() == "generator":
            await self._run_effect_pipeline(
                ctx, "random generator" + (" -fr" if options.get("fullrandom") else "")
            )
            return
        if options.get("fullrandom"):
            timing = "".join(
                f" -{key} {options[key]}" for key in ("start", "stop") if key in options
            )
            await self._run_effect_pipeline(
                ctx, "random visual -fullrandom" + timing, source=media
            )
            return
        chosen = _random_effect_choices(1)[0]
        await self._apply_image_effect(
            ctx,
            chosen,
            source=media,
            **options,
            note=f"Applied: random ({chosen})",
        )

    @commands.command(
        name="meme", extras={"usage": "<text> [media] [-scale 5 [bottom-scale]]"}
    )
    async def meme(self, ctx: Context, *, argument: str = "") -> None:
        """Add impact-style top and bottom text to a User/Emoji/Media URL.

        Text and media may be supplied in either order. Use `|` to split top
        and bottom text, or quote the full caption to keep it on one line.

        -# -scale      Text scale from 0.1 to 10; one value applies to both
        -#              lines and two values set top and bottom independently.
        """
        media, options = _parse_meme_argument(
            argument,
            attachment_available=bool(getattr(ctx.message, "attachments", ())),
        )
        await self._apply_image_effect(ctx, "meme", source=media, **options)

    @commands.command(
        name="wiggle",
        extras={"usage": "<media> [-amount 8 -speed 1]"},
    )
    async def wiggle(self, ctx: Context, *, argument: str = "") -> None:
        """Make a User/Emoji/Media URL wiggle.

        -# -amount    Change how far the media moves. Defaults to 8.
        -# -speed     Change the animation speed. Defaults to 1.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "amount": (("strength",), float, 8.0),
                "speed": (("s",), float, 1.0),
            },
        )
        await self._apply_image_effect(ctx, "wiggle", source=media, **options)

    async def _parsed_effect(
        self,
        ctx: Context,
        effect: str,
        argument: str,
        *,
        values: dict[str, tuple[tuple[str, ...], type, Any]] | None = None,
        switches: dict[str, tuple[str, ...]] | None = None,
    ) -> None:
        media, options = _parse_effect_flags(
            argument,
            values=values,
            switches=switches,
        )
        await self._apply_image_effect(ctx, effect, source=media, **options)

    @commands.command(
        name="lag",
        extras={
            "usage": (
                "<media> [-amount 4] [-method random|freeze|stutter|drop|jitter] "
                "[-multi]"
            )
        },
    )
    async def lag(self, ctx: Context, *, argument: str = "") -> None:
        """Make a User/Emoji/Media URL lag at randomized moments.

        -# -method    Pick random, freeze, stutter, drop, or jitter.
        -# -multi     Combine more than one lag method.
        """
        await self._parsed_effect(
            ctx,
            "lag",
            argument,
            values={
                "amount": (("a",), int, 4),
                "method": (("type", "m"), str, "random"),
            },
            switches={"multi": ("multiple", "combine")},
        )

    @commands.command(
        name="shuffle",
        extras={"usage": "[media] [-start 0 -stop 0]"},
    )
    async def shuffle(self, ctx: Context, *, argument: str = "") -> None:
        """Shuffle the voice queue, or the frame order of supplied media.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        # ``shuffle`` is also the established media-frame effect.  Keep that
        # command intact while making a bare invocation in a voice channel the
        # queue shuffle requested by Voice Master.  Attachments and replies are
        # deliberately left on the media path so ``fish shuffle`` still works
        # for files without requiring an extra argument.
        message = getattr(ctx, "message", None)
        has_attachments = bool(getattr(message, "attachments", None))
        has_reply = getattr(message, "reference", None) is not None
        author_voice = getattr(getattr(ctx, "author", None), "voice", None)
        voice_channel = getattr(author_voice, "channel", None)
        get_cog = getattr(getattr(ctx, "bot", None), "get_cog", None)
        voice_cog = get_cog("Voice Master") if callable(get_cog) else None
        shuffle_queue = getattr(voice_cog, "_shuffle_impl", None)
        if (
            not argument.strip()
            and getattr(ctx, "guild", None) is not None
            and voice_channel is not None
            and not has_attachments
            and not has_reply
            and callable(shuffle_queue)
        ):
            await cast(Callable[..., Awaitable[Any]], shuffle_queue)(ctx)
            return

        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(ctx, "shuffle", source=media, **options)

    @commands.command(
        name="average-colors",
        aliases=(
            "averagecolors",
            "avgcolors",
            "avgcs",
            "average-colours",
            "averagecolours",
            "avgcolours",
            "averagecolor",
            "avgcolor",
            "averagecolour",
            "avgcolour",
            "avgc",
        ),
        extras={"usage": "[media] [-count 1-12] [-fullrandom]"},
    )
    async def average_colors(self, ctx: Context, *, media: str = "") -> None:
        """Create a palette from an image, emoji, avatar, or the first frame of a GIF."""
        source, opts = _parse_effect_flags(media, values=EXTRA_EFFECTS["averagecolors"])
        tokens = source.split()
        for i in (0, -1):
            if tokens and re.fullmatch(r"[0-9]{1,2}", tokens[i]):
                opts["count"] = int(tokens.pop(i))
                break
        await self._average_colors_effect(
            ctx,
            source=" ".join(tokens),
            count=opts["count"] if "count" in opts else random_module.randint(2, 12),
        )

    @commands.command(
        name="tint",
        extras={"usage": "<media> [-color #5865f2 -amount 0.35]"},
    )
    async def tint(self, ctx: Context, *, argument: str = "") -> None:
        """Tint a User/Emoji/Media URL with a CSS color or hex value."""
        await self._parsed_effect(
            ctx,
            "tint",
            argument,
            values={
                "color": (("c",), str, "#5865f2"),
                "amount": (("strength", "a"), float, 0.35),
            },
        )

    @commands.command(name="implode", extras={"usage": "<media> [-strength 0.5]"})
    async def implode(self, ctx: Context, *, argument: str = "") -> None:
        """Pull a User/Emoji/Media URL inward toward its center."""
        if await self._studio_variant(ctx, "implode", argument):
            return
        await self._parsed_effect(
            ctx,
            "implode",
            argument,
            values={"strength": (("amount", "s"), float, 0.5)},
        )

    @commands.command(name="explode", extras={"usage": "<media> [-strength 0.5]"})
    async def explode(self, ctx: Context, *, argument: str = "") -> None:
        """Push a User/Emoji/Media URL outward from its center."""
        if await self._studio_variant(ctx, "explode", argument):
            return
        await self._parsed_effect(
            ctx,
            "explode",
            argument,
            values={"strength": (("amount", "s"), float, 0.5)},
        )

    @commands.command(name="sharpen", extras={"usage": "<media> [-amount 2]"})
    async def sharpen(self, ctx: Context, *, argument: str = "") -> None:
        """Sharpen a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "sharpen",
            argument,
            values={"amount": (("strength", "a"), float, 2.0)},
        )

    @commands.command(
        name="legoify",
        aliases=("legofy",),
        extras={"usage": "<media> [-size 12]"},
    )
    async def legoify(self, ctx: Context, *, argument: str = "") -> None:
        """Turn a User/Emoji/Media URL into a grid of Lego-like studs."""
        await self._parsed_effect(
            ctx,
            "legoify",
            argument,
            values={"size": (("block", "s"), int, 12)},
        )

    @commands.command(
        name="bounce",
        extras={"usage": "<media> [-amount 20 -speed 1]"},
    )
    async def bounce(self, ctx: Context, *, argument: str = "") -> None:
        """Bounce a User/Emoji/Media URL in an animated loop."""
        await self._parsed_effect(
            ctx,
            "bounce",
            argument,
            values={
                "amount": (("height", "a"), float, 20.0),
                "speed": (("s",), float, 1.0),
            },
        )

    @commands.command(name="fisheye", extras={"usage": "<media> [-strength 0.65]"})
    async def fisheye(self, ctx: Context, *, argument: str = "") -> None:
        """Apply a fisheye distortion to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "fisheye",
            argument,
            values={"strength": (("amount", "s"), float, 0.65)},
        )

    @commands.command(name="sepia", extras={"usage": "<media> [-amount 1]"})
    async def sepia(self, ctx: Context, *, argument: str = "") -> None:
        """Apply a sepia effect to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "sepia",
            argument,
            values={"amount": (("strength", "a"), float, 1.0)},
        )

    @commands.command(name="pixelate", extras={"usage": "<media> [-size 12]"})
    async def pixelate(self, ctx: Context, *, argument: str = "") -> None:
        """Pixelate a User/Emoji/Media URL."""
        if await self._studio_variant(ctx, "pixelate", argument):
            return
        await self._parsed_effect(
            ctx,
            "pixelate",
            argument,
            values={"size": (("block", "s"), int, 12)},
        )

    @commands.command(
        name="slidein",
        aliases=("slide-in",),
        extras={"usage": "<media> [-direction left -duration 1]"},
    )
    async def slide_in(self, ctx: Context, *, argument: str = "") -> None:
        """Slide a User/Emoji/Media URL into frame."""
        await self._parsed_effect(
            ctx,
            "slidein",
            argument,
            values={
                "direction": (("dir",), str, "left"),
                "duration": (("d",), float, 1.0),
            },
        )

    @commands.command(
        name="slideout",
        aliases=("slide-out",),
        extras={"usage": "<media> [-direction left -duration 1]"},
    )
    async def slide_out(self, ctx: Context, *, argument: str = "") -> None:
        """Slide a User/Emoji/Media URL out of frame."""
        await self._parsed_effect(
            ctx,
            "slideout",
            argument,
            values={
                "direction": (("dir",), str, "left"),
                "duration": (("d",), float, 1.0),
            },
        )

    @commands.command(name="vignette", extras={"usage": "<media> [-amount 0.65]"})
    async def vignette(self, ctx: Context, *, argument: str = "") -> None:
        """Darken the edges of a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "vignette",
            argument,
            values={"amount": (("strength", "a"), float, 0.65)},
        )

    @commands.command(
        name="resize",
        aliases=("size",),
        extras={"usage": "<media> [-scale 1 -ratio 16:9]"},
    )
    async def resize(self, ctx: Context, *, argument: str = "") -> None:
        """Resize a User/Emoji/Media URL.

        -# -scale  Scale both dimensions by a multiplier.
        -# -ratio  Crop to an aspect ratio such as 16:9.
        -# -size   Set an exact size such as 1280x720.
        """
        if await self._studio_variant(ctx, "resize", argument):
            return
        media, options = _parse_effect_flags(
            argument,
            values={
                "scale": (("s",), float, 1.0),
                "ratio": (("aspect", "r"), str, ""),
                "size": (("dimensions", "dim"), str, ""),
            },
        )
        if not options["size"]:
            tokens = shlex.split(media)
            if tokens and RESIZE_DIMENSIONS_RE.fullmatch(tokens[-1]):
                options["size"] = tokens.pop()
                media = " ".join(tokens)
        await self._apply_image_effect(
            ctx,
            "resize",
            source=media,
            **options,
        )

    @commands.command(
        name="text-effect",
        aliases=("addtext",),
        extras={
            "usage": (
                '<media> -text "hello" [-font Roboto -size 48 -position center '
                "-color #ffffff -style outline -bold]"
            )
        },
    )
    async def text_effect(self, ctx: Context, *, argument: str = "") -> None:
        """Add styled Unicode and emoji text to a User/Emoji/Media URL.

        -# -text      Text to draw, including Unicode or Discord emoji.
        -# -font      One of the bundled font family names.
        -# -size      Font size from 8 to 512.
        -# -position  A named position such as center or bottom-right.
        -# -style     Use normal, outline, shadow, or box.
        -# -bold      Enable the bold font variation or bold rendering.
        """
        media, options = _parse_effect_flags(
            argument,
            values=PIPELINE_EFFECTS["text"][1],
            switches=PIPELINE_EFFECTS["text"][2],
        )
        if not options["text"] and "|" in media:
            media, text = media.split("|", 1)
            options["text"] = text.strip()
        await self._apply_text_effect(ctx, source=media.strip(), **options)

    @commands.command(
        name="combine",
        aliases=("joinmedia", "stackmedia"),
        extras={
            "usage": (
                "<media> -second <media> [-position right -mode resize -audio mix]"
            )
        },
    )
    async def combine_effect(self, ctx: Context, *, argument: str = "") -> None:
        """Combine two User/Emoji/Media URLs on one extended canvas.

        -# -second    The second item to place beside the first.
        -# -position  Place it at top, bottom, left, or right.
        -# -mode      Resize proportionally, stretch, or keep original size.
        -# -audio     Mix both sources, use first/second, or use none.
        """
        media, options = _parse_effect_flags(
            argument,
            values=PIPELINE_EFFECTS["combine"][1],
        )
        second_source = str(options.pop("second", "")).strip()
        await self._apply_combine_effect(
            ctx,
            source=media.strip(),
            second_source=second_source,
            **options,
        )

    @commands.command(name="distort", extras={"usage": "<media> [-amount 0.25]"})
    async def distort(self, ctx: Context, *, argument: str = "") -> None:
        """Shear and distort a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "distort",
            argument,
            values={"amount": (("strength", "a"), float, 0.25)},
        )

    @commands.command(name="grain", extras={"usage": "<media> [-amount 20]"})
    async def grain(self, ctx: Context, *, argument: str = "") -> None:
        """Add monochrome grain to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "grain",
            argument,
            values={"amount": (("strength", "a"), float, 20.0)},
        )

    @commands.command(
        name="rotate",
        aliases=("rotation",),
        extras={"usage": "<media> [-degrees 90]"},
    )
    async def rotate(self, ctx: Context, *, argument: str = "") -> None:
        """Rotate a User/Emoji/Media URL by a number of degrees."""
        if await self._studio_variant(ctx, "rotate", argument):
            return
        await self._parsed_effect(
            ctx,
            "rotate",
            argument,
            values={"degrees": (("angle", "d"), float, 90.0)},
        )

    @commands.command(name="noise", extras={"usage": "<media> [-amount 20]"})
    async def noise(self, ctx: Context, *, argument: str = "") -> None:
        """Add colored noise to a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "noise",
            argument,
            values={"amount": (("strength", "a"), float, 20.0)},
        )

    @commands.command(name="brightness", extras={"usage": "<media> [-amount 1]"})
    async def brightness(self, ctx: Context, *, argument: str = "") -> None:
        """Adjust the brightness of a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "brightness",
            argument,
            values={"amount": (("value", "a"), float, 1.0)},
        )

    @commands.command(name="contrast", extras={"usage": "<media> [-amount 1]"})
    async def contrast(self, ctx: Context, *, argument: str = "") -> None:
        """Adjust the contrast of a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "contrast",
            argument,
            values={"amount": (("value", "a"), float, 1.0)},
        )

    @commands.command(name="saturation", extras={"usage": "<media> [-amount 1]"})
    async def saturation(self, ctx: Context, *, argument: str = "") -> None:
        """Adjust the saturation of a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "saturation",
            argument,
            values={"amount": (("value", "a"), float, 1.0)},
        )

    @commands.command(name="exposure", extras={"usage": "<media> [-stops 0]"})
    async def exposure(self, ctx: Context, *, argument: str = "") -> None:
        """Adjust the exposure of a User/Emoji/Media URL."""
        await self._parsed_effect(
            ctx,
            "exposure",
            argument,
            values={"stops": (("amount", "s"), float, 0.0)},
        )

    @commands.command(
        name="reverse",
        extras={"usage": "<media> [-start 0 -stop 0 -duration 0]"},
    )
    async def reverse(self, ctx: Context, *, argument: str = "") -> None:
        """Reverse a User/Emoji/Media URL.

        -# -start     Start reversing at this time in seconds.
        -# -stop      Stop reversing at this time in seconds.
        -# -duration  Reverse for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "reverse", source=media, **options)

    @commands.command(name="adhd", extras={"usage": "<media>"})
    async def adhd(self, ctx: Context, *, media: str = "") -> None:
        """Randomly speed up and slow down a User/Emoji/Media URL."""
        await self._apply_video_effect(ctx, "adhd", source=media)

    @commands.command(
        name="convert",
        aliases=("covert",),
        extras={"usage": "<media> [-format mp4] | <amount> <unit> [to|into] <unit>"},
    )
    async def convert_command(self, ctx: Context, *, argument: str = "") -> None:
        """Convert media files, currencies, or measurements.

        Media conversion accepts a User/Emoji/Media URL and can use
        ``-format`` to choose another file format. Values can be converted
        between supported currencies, Robux, crypto, stocks, temperatures,
        distances, and time units, for example ``10 usd to pounds``,
        ``1btc``, ``100 robux``, or ``5m into sec``. A bare ``100f``/``100c``
        swaps Fahrenheit and Celsius automatically; specify a target for
        Kelvin or another unit.

        Accepted media output formats:
        - ``mp4``, ``mov``, and ``webm`` for video.
        - ``gif`` for images, animations, video, or an audio waveform.
        - ``mp3``, ``wav``, ``ogg``, and ``opus`` for audio.
        Input can be a User/Emoji/Media URL or an attachment. Video outputs
        require video input, while audio outputs require an audio track.

        -# -format    Choose the output format for media. Defaults to MP4.
        """
        conversion = parse_conversion_expression(argument)
        if conversion is not None:
            try:
                async with ctx.typing():
                    result = await convert_request(ctx, conversion)
            except ConversionError as error:
                raise commands.BadArgument(str(error)) from error
            await ctx.send(result, allowed_mentions=discord.AllowedMentions.none())
            return

        media, options = _parse_effect_flags(
            argument,
            values={"format": (("f",), str, "mp4")},
        )
        # The text command also accepts the concise ``convert gif`` form.
        # Without this normalization, ``gif`` is treated as a media source
        # and the resolver quite correctly rejects it as an unsupported URL;
        # an attached (or replied-to) video is therefore never reached.
        # Only consume a positional format when ``-format`` was not supplied,
        # preserving the existing flag form and allowing URLs/filenames that
        # happen to contain a format-like token later in the input.
        if str(options.get("format", "mp4")).casefold() == "mp4" and media:
            try:
                positional = shlex.split(media)
            except ValueError:
                positional = []
            if positional and positional[0].casefold() in MEDIA_OUTPUT_FORMATS:
                options["format"] = positional[0].casefold()
                # Keep URLs intact. ``shlex.join`` would add shell quotes
                # around query strings, which would then become part of the
                # media URL passed to the resolver.
                media = " ".join(positional[1:])
        await self._convert_effect(ctx, str(options["format"]), source=media)

    @commands.command(
        name="togif",
        aliases=("to-gif", "makegif", "make-gif"),
        extras={"usage": "[media]"},
    )
    async def togif_command(self, ctx: Context, *, media: str = "") -> None:
        """Convert media to a compact GIF. Audio-only files become silent waveforms."""
        await self._convert_effect(ctx, "gif", source=media.strip())

    @commands.command(
        name="currency",
        aliases=("money",),
        extras={"usage": "<amount><asset> [to <asset>]"},
    )
    async def currency_command(self, ctx: Context, *, argument: str = "") -> None:
        """Convert fiat, virtual currencies, crypto, or supported stocks to USD."""
        conversion = parse_conversion_expression(argument)
        if conversion is None or conversion.kind != "currency":
            raise commands.BadArgument(
                "Use a currency value such as `1btc`, `100 robux`, or `10 usd to eur`."
            )
        try:
            async with ctx.typing():
                result = await convert_request(ctx, conversion)
        except ConversionError as error:
            raise commands.BadArgument(str(error)) from error
        await ctx.send(result, allowed_mentions=discord.AllowedMentions.none())

    @commands.group(name="crop", invoke_without_command=True)
    async def crop_group(self, ctx: Context) -> None:
        """Crop a User/Emoji/Media URL into a shape."""
        await ctx.send_help(ctx.command)

    @crop_group.command(
        name="circle",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def crop_group_circle(self, ctx: Context, *, argument: str = "") -> None:
        """Crop a User/Emoji/Media URL into a circle.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "crop",
            source=media,
            shape="circle",
            **options,
        )

    @crop_group.command(
        name="triangle",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def crop_group_triangle(self, ctx: Context, *, argument: str = "") -> None:
        """Crop a User/Emoji/Media URL into a triangle.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "crop",
            source=media,
            shape="triangle",
            **options,
        )

    @commands.group(name="fade", invoke_without_command=True)
    async def fade_group(self, ctx: Context) -> None:
        """Fade a User/Emoji/Media URL in or out."""
        await ctx.send_help(ctx.command)

    @fade_group.command(
        name="in",
        extras={"usage": "<media> [-duration 1]"},
    )
    async def fade_group_in(self, ctx: Context, *, argument: str = "") -> None:
        """Fade a User/Emoji/Media URL in from transparent or black."""
        await self._parsed_effect(
            ctx,
            "fadein",
            argument,
            values={"duration": (("d",), float, 1.0)},
        )

    @fade_group.command(
        name="out",
        extras={"usage": "<media> [-duration 1]"},
    )
    async def fade_group_out(self, ctx: Context, *, argument: str = "") -> None:
        """Fade a User/Emoji/Media URL out to transparent or black."""
        await self._parsed_effect(
            ctx,
            "fadeout",
            argument,
            values={"duration": (("d",), float, 1.0)},
        )

    @commands.group(name="mirror", invoke_without_command=True)
    async def mirror_group(self, ctx: Context) -> None:
        """Mirror one side of a User/Emoji/Media URL onto the other."""
        await ctx.send_help(ctx.command)

    @mirror_group.command(
        name="bottom",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def mirror_group_bottom(self, ctx: Context, *, argument: str = "") -> None:
        """Mirror the bottom half of a User/Emoji/Media URL.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media,
            direction="bottom",
            **options,
        )

    @mirror_group.command(
        name="right",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def mirror_group_right(self, ctx: Context, *, argument: str = "") -> None:
        """Mirror the right half of a User/Emoji/Media URL.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media,
            direction="right",
            **options,
        )

    @mirror_group.command(
        name="left",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def mirror_group_left(self, ctx: Context, *, argument: str = "") -> None:
        """Mirror the left half of a User/Emoji/Media URL.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media,
            direction="left",
            **options,
        )

    @mirror_group.command(
        name="top",
        extras={"usage": "<media> [-start 0 -stop 0]"},
    )
    async def mirror_group_top(self, ctx: Context, *, argument: str = "") -> None:
        """Mirror the top half of a User/Emoji/Media URL.

        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        """
        media, options = _parse_effect_flags(argument)
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media,
            direction="top",
            **options,
        )

    @commands.group(
        name="overlay",
        invoke_without_command=True,
        extras={
            "usage": (
                "<media> <user|media|emoji|image|video|flag> [name|id|random] "
                "[-opacity 70 -scale 1 -size 100x100 -start 0 -stop 0 "
                "-position center -x 0 -y 0 -stretch -extend -no-audio -fr]"
            )
        },
    )
    async def overlay_group(self, ctx: Context, *, argument: str = "") -> None:
        """Overlay a user, emoji, image, video, flag, or media URL.

        -# -opacity/-op  Change overlay opacity from 0 to 100%. Defaults to 70.
        -# -fr           Randomize the overlay size and position within the background.
        """
        preset, _, rest = argument.strip().partition(" ")
        if preset.casefold() in studio.OVERLAYS:
            await self._studio(ctx, preset.casefold(), rest)
            return
        # With no positional argument, two attachments are a complete overlay
        # request: the first is the background and the second is the overlay.
        # Do this check before sending help so attachment-only invocations such
        # as ``fish overlay`` are handled the same way as URL invocations.
        if not argument.strip() and len(ctx.message.attachments) < 2:
            await ctx.send_help(ctx.command)
            return
        source, second_source, options = _parse_overlay_text_argument(argument)
        options["overlay_audio"] = not bool(options.pop("no_audio", False))
        second_attachment = None
        if not second_source and len(ctx.message.attachments) > 1:
            # An explicit source (including ``-overlay``) still takes
            # precedence. Otherwise use the second attachment instead of the
            # default random overlay.
            second_attachment = ctx.message.attachments[1]
        await self._apply_image_effect(
            ctx,
            "overlay",
            source=source,
            second_source=second_source,
            second_attachment=second_attachment,
            **options,
        )

    @overlay_group.command(
        name="flag",
        extras={"usage": "<media> [-flag pride -opacity 35]"},
    )
    async def overlay_group_flag(self, ctx: Context, *, argument: str = "") -> None:
        """Overlay a pride, country, or pirate flag on a User/Emoji/Media URL.

        -# -flag       Choose a pride flag, pirate flag, country name, or code.
        -# -opacity/-op Change the flag opacity from 0 to 100%. Defaults to 35.
        """
        media, options = _parse_effect_flags(
            argument,
            values={
                "flag": (("f",), str, "pride"),
                "opacity": (("o", "op"), float, 35.0),
            },
        )
        flag = str(options.pop("flag"))
        if flag == "pride" and not re.search(
            r"(?:^|\s)-{1,2}(?:flag|f)(?:[=\s]|$)", argument
        ):
            media, positional = _positional_flag(media)
            if positional is not None:
                flag = positional
        options["overlay_data"] = await self._flag_data(ctx, flag)
        options["_flag_name"] = flag
        options["stretch"] = True
        await self._apply_image_effect(ctx, "overlay", source=media, **options)

    @commands.group(name="bass", invoke_without_command=True)
    async def bass_group(self, ctx: Context) -> None:
        """Change the bass of a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @bass_group.command(
        name="boost",
        extras={"usage": "<media> [-gain 12 -start 0 -stop 0 -duration 0]"},
    )
    async def bass_group_boost(self, ctx: Context, *, argument: str = "") -> None:
        """Boost the bass of a User/Emoji/Media URL.

        -# -gain    Change the bass gain in decibels. Defaults to 12.
        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(gain=(("amount", "g"), float, 12.0)),
        )
        await self._apply_video_effect(ctx, "bassboost", source=media, **options)

    @bass_group.command(
        name="lower",
        extras={"usage": "<media> [-gain 12 -start 0 -stop 0 -duration 0]"},
    )
    async def bass_group_lower(self, ctx: Context, *, argument: str = "") -> None:
        """Lower the bass of a User/Emoji/Media URL.

        -# -gain    Change the bass reduction in decibels. Defaults to 12.
        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(gain=(("amount", "g"), float, 12.0)),
        )
        await self._apply_video_effect(ctx, "basslower", source=media, **options)

    @commands.command(
        name="sound-effects",
        aliases=("soundeffects", "sfx"),
    )
    async def sound_effects_catalog(self, ctx: Context) -> None:
        """Show every bundled sound effect and its ID."""
        entries = [
            (f"**{effect.display_name}**")
            for effect in audio_effect_catalog()  # sorted already here by id, no need for resorting.
        ]
        pager = SimplePages(entries, ctx=ctx, per_page=15)
        pager.embed.title = "Sound effects list"
        pager.embed.colour = ctx.bot.embedcolor
        await pager.start(ctx)

    @commands.group(name="audio", invoke_without_command=True)
    async def audio_group(self, ctx: Context) -> None:
        """Apply an audio effect to a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @audio_group.command(name="adhd", extras={"usage": "<media>"})
    async def audio_group_adhd(self, ctx: Context, *, media: str = "") -> None:
        """Randomly speed up and slow down a User/Emoji/Media URL."""
        await self._apply_video_effect(ctx, "adhd", source=media)

    @audio_group.command(
        name="volume",
        extras={"usage": "<media> [-volume 1 -start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_volume(self, ctx: Context, *, argument: str = "") -> None:
        """Change the volume of a User/Emoji/Media URL.

        -# -volume    Change the volume multiplier. Defaults to 1.
        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(volume=(("amount", "v"), float, 1.0)),
        )
        await self._apply_video_effect(ctx, "volume", source=media, **options)

    @audio_group.command(
        name="reverse",
        extras={"usage": "<media> [-start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_reverse(self, ctx: Context, *, argument: str = "") -> None:
        """Reverse the audio of a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audioreverse", source=media, **options)

    @audio_group.command(
        name="reverb",
        extras={"usage": "<media> [-room 0.5 -start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_reverb(self, ctx: Context, *, argument: str = "") -> None:
        """Add reverb to a User/Emoji/Media URL.

        -# -room    Change the reverb room size. Defaults to 0.5.
        -# -start   Start the effect at this time in seconds.
        -# -stop    Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(room=(("amount", "r"), float, 0.5)),
        )
        await self._apply_video_effect(ctx, "audioreverb", source=media, **options)

    @audio_group.command(name="extract", extras={"usage": "<media>"})
    async def audio_group_extract(self, ctx: Context, *, media: str = "") -> None:
        """Extract audio tracks from a User/Emoji/Media URL."""
        await self._apply_video_effect(ctx, "extract", source=media)

    @audio_group.command(
        name="replace",
        extras={"usage": "<media> -audio <media>"},
    )
    async def audio_group_replace(self, ctx: Context, *, argument: str = "") -> None:
        """Replace the audio of a User/Emoji/Media URL.

        -# -audio    The audio file that replaces the original audio.
        """
        media, options = _parse_effect_flags(
            argument,
            values={"audio": (("second", "a"), str, "")},
        )
        second_source = str(options.pop("audio"))
        await self._apply_video_effect(
            ctx,
            "audioreplace",
            source=media,
            second_source=second_source,
        )

    @audio_group.command(
        name="overlay",
        extras={
            "usage": (
                "<media> -audio <media> [-at 0 -start 0 -stop 0 "
                "-duration 0 -volume 1 -pitch 0 -random-time]"
            )
        },
    )
    async def audio_group_overlay(self, ctx: Context, *, argument: str = "") -> None:
        """Mix audio into a User/Emoji/Media URL.

        -# -audio        Choose the audio or video source to mix in.
        -# -at           Place the inserted audio at this time in seconds.
        -# -start        Trim the start of the inserted audio.
        -# -stop         Stop the inserted audio at this source time.
        -# -duration     Limit how long the inserted audio plays.
        -# -volume       Change the inserted audio volume from 0 to 5.
        -# -pitch        Change the inserted audio by -12 to 12 semitones.
        -# -random-time  Choose a random placement in the main media.
        """
        media, options = _parse_effect_flags(
            argument,
            values=PIPELINE_EFFECTS["audiooverlay"][1],
            switches=PIPELINE_EFFECTS["audiooverlay"][2],
        )
        second_source = str(options.pop("audio"))
        await self._apply_video_effect(
            ctx,
            "audiooverlay",
            source=media,
            second_source=second_source,
            **options,
        )

    @audio_group.command(
        name="sound-effect",
        aliases=("soundeffect", "sfx"),
        extras={
            "usage": (
                "[media] [id|name|random] [-at 0 -start 0 -stop 0 "
                "-duration 0 -volume 1 -pitch 0 -speed 1 "
                "-random-time true -loop -fade-in 0 -fade-out 0 -fr]"
            )
        },
    )
    async def audio_group_sound_effect(
        self,
        ctx: Context,
        *,
        argument: str = "",
    ) -> None:
        """Mix a bundled sound effect into a User/Emoji/Media URL.

        -# -effect       Choose a catalog ID, name, or random.
        -# -at           Place the sound at this time in seconds.
        -# -start        Trim the start of the sound effect.
        -# -stop         Stop the sound effect at this source time.
        -# -duration     Limit how long the sound effect plays.
        -# -volume       Change the sound volume from 0 to 5.
        -# -pitch        Change the sound by -12 to 12 semitones.
        -# -speed        Change the sound speed from 0.25 to 4.
        -# -random-time  Randomize placement. Defaults to true. Use false to disable.
        -# -loop         Repeat the sound until the main media ends.
        -# -fade-in      Fade the sound in for this many seconds.
        -# -fade-out     Fade the sound out for this many seconds.
        -# -fr           Randomize the sound pitch and speed.
        """
        media, options = _parse_effect_flags(
            argument,
            values=PIPELINE_EFFECTS["soundeffect"][1],
            switches=PIPELINE_EFFECTS["soundeffect"][2],
        )
        selector = str(options.pop("effect", "random"))
        media, selector = _extract_sound_effect_selector(media, selector)
        await self._mix_sound(ctx, media, selector, options)

    async def _mix_sound(
        self, ctx: Context, media: str, selector: str, options: dict[str, Any]
    ) -> None:
        options = _prepare_sound_effect_options(options)
        try:
            selected = find_audio_effect(selector)
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error
        sound_data = await asyncio.to_thread(selected.path.read_bytes)
        await self._apply_video_effect(
            ctx,
            "soundeffect",
            source=media,
            second_data=sound_data,
            note=f"Sound effect: {selected.label}",
            **options,
        )

    @audio_group.command(
        name="destroy",
        extras={"usage": "<media> [-amount 6 -start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_destroy(self, ctx: Context, *, argument: str = "") -> None:
        """Destroy the audio quality of a User/Emoji/Media URL.

        -# -amount    Change how heavily the audio is destroyed. Defaults to 6.
        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(amount=(("strength", "a"), int, 6)),
        )
        await self._apply_video_effect(ctx, "audiodestroy", source=media, **options)

    @audio_group.command(
        name="compress",
        extras={"usage": "<media> [-ratio 4 -start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_compress(self, ctx: Context, *, argument: str = "") -> None:
        """Compress the audio of a User/Emoji/Media URL.

        -# -ratio    Change the compression ratio. Defaults to 4.
        -# -start    Start the effect at this time in seconds.
        -# -stop     Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(ratio=(("r",), float, 4.0)),
        )
        await self._apply_video_effect(ctx, "audiocompress", source=media, **options)

    @audio_group.command(
        name="channels-combine",
        aliases=("mono",),
        extras={"usage": "<media> [-start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_channels_combine(
        self, ctx: Context, *, argument: str = ""
    ) -> None:
        """Combine the audio channels of a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "channelscombine", source=media, **options)

    @audio_group.command(
        name="pitch",
        extras={"usage": "<media> [-semitones 3 -start 0 -stop 0 -duration 0]"},
    )
    async def audio_group_pitch(self, ctx: Context, *, argument: str = "") -> None:
        """Change the pitch of a User/Emoji/Media URL.

        -# -semitones  Change pitch from -12 to 12 semitones.
        -# -start      Start the effect at this time in seconds.
        -# -stop       Stop the effect at this time in seconds.
        -# -duration   Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(
            argument,
            values=_audio_values(semitones=(("amount", "s"), float, 3.0)),
        )
        await self._apply_video_effect(ctx, "audiopitch", source=media, **options)

    @audio_group.command(name="underwater", extras={"usage": "<media> [timing flags]"})
    async def audio_group_underwater(self, ctx: Context, *, argument: str = "") -> None:
        """Apply an underwater effect to a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audiounderwater", source=media, **options)

    @audio_group.command(name="nightcore", extras={"usage": "<media> [timing flags]"})
    async def audio_group_nightcore(self, ctx: Context, *, argument: str = "") -> None:
        """Apply a nightcore effect to a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audionightcore", source=media, **options)

    @audio_group.command(
        name="deepvoice",
        aliases=("deep-voice",),
        extras={"usage": "<media> [timing flags]"},
    )
    async def audio_group_deepvoice(self, ctx: Context, *, argument: str = "") -> None:
        """Lower the voice of a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audiodeepvoice", source=media, **options)

    @audio_group.command(name="surround", extras={"usage": "<media> [timing flags]"})
    async def audio_group_surround(self, ctx: Context, *, argument: str = "") -> None:
        """Widen the stereo field of a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audiosurround", source=media, **options)

    @audio_group.command(name="echo", extras={"usage": "<media> [timing flags]"})
    async def audio_group_echo(self, ctx: Context, *, argument: str = "") -> None:
        """Add an echo to a User/Emoji/Media URL.

        -# -start     Start the effect at this time in seconds.
        -# -stop      Stop the effect at this time in seconds.
        -# -duration  Apply the effect for this many seconds.
        """
        media, options = _parse_effect_flags(argument, values=_audio_values())
        await self._apply_video_effect(ctx, "audioecho", source=media, **options)

    @commands.command()
    async def mediainfo(self, ctx: Context, *, media: str = "") -> None:
        """Show size, dimensions, duration, frame rate, bitrate and codecs."""
        await self._inspect(ctx, "mediainfo", media)

    @commands.command(extras={"usage": "[media] [-srt]"})
    @commands.max_concurrency(1, wait=False)
    async def transcribe(self, ctx: Context, *, media: str = "") -> None:
        """Transcribe up to five minutes of audio locally. Add -srt for subtitles."""
        source, opts = _parse_effect_flags(media, switches={"srt": ("subtitles",)})
        await self._inspect(ctx, "transcribe", source, srt=opts["srt"])

    @commands.command(extras={"usage": "[media] [-lang japanese]"})
    async def ocr(self, ctx: Context, *, media: str = "") -> None:
        """Read image text locally. Defaults to English and Japanese."""
        await self._read_text(ctx, media, False)

    @commands.command(
        aliases=["ocrtr"], extras={"usage": "[media] [-from auto] [-to english]"}
    )
    async def ocrtranslate(self, ctx: Context, *, media: str = "") -> None:
        """Auto-detect image text and translate it to English. Only text goes to Google Translate."""
        await self._read_text(ctx, media, True)

    async def _read_text(self, ctx: Context, media: str, translated: bool) -> None:
        source, opts = _parse_effect_flags(
            media,
            values={
                "lang": (("language", "from"), str, "auto"),
                "to": (("target",), str, "en"),
            },
        )
        try:
            lang = inspection.language(opts["lang"])
            dest = inspection.language(opts["to"], target=True) if translated else ""
        except ValueError as exc:
            raise commands.BadArgument(str(exc)) from exc
        await self._inspect(
            ctx, "ocrtranslate" if translated else "ocr", source, lang=lang, dest=dest
        )

    async def _inspect(
        self,
        ctx: Context,
        action: str,
        source: str,
        *,
        lang: str = "auto",
        dest: str = "",
        srt: bool = False,
    ) -> None:
        url = await self._resolve_effect_media(ctx, source)
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            try:
                data = await self._fetch_effect_media(ctx, url)
                text = await inspection.inspect_media(data, action, lang=lang, srt=srt)
                del data
            except ValueError as exc:
                raise commands.BadArgument(str(exc)) from exc
        if action == "mediainfo":
            rows = []
            for line in text.splitlines():
                label, _, value = line.partition(": ")
                rows.append(f"**{label}** · {discord.utils.escape_markdown(value)}")
            view = ui.LayoutView(timeout=None)
            view.add_item(
                ui.Container(
                    ui.TextDisplay("## Media info"),
                    ui.Separator(),
                    ui.TextDisplay("\n".join(rows)),
                    accent_color=ctx.embed_color,
                )
            )
            await ctx.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            return
        if dest:
            if len(text.encode()) > 1800:
                raise commands.BadArgument(
                    "Too much text to translate at once. Crop the image or use ocr for the full text."
                )
            try:
                async with ctx.typing(), asyncio.timeout(15):
                    result = await translate(
                        text,
                        src="ja" if lang == "vertical" else lang,
                        dest=dest,
                        session=ctx.session,
                    )
            except Exception:
                raise commands.BadArgument(
                    "I couldn't translate that text right now. Try ocr to read it without translation."
                ) from None
            text = result.translated
        safe = discord.utils.escape_markdown(text)
        if srt or len(safe) > 1950:
            filename = "subtitles.srt" if srt else action + ".txt"
            await ctx.send(file=discord.File(BytesIO(text.encode()), filename=filename))
        else:
            await ctx.send(
                safe,
                allowed_mentions=discord.AllowedMentions.none(),
                suppress_embeds=True,
            )

    async def _typewriter_media(
        self,
        ctx: Context,
        source: str,
        options: dict[str, Any],
        attachment: discord.Attachment | None = None,
    ) -> str:
        # A plain text reply should not silently become someone's avatar or
        # borrow an unrelated upload from earlier in the channel.
        if options.get("transparent") or options.get("background"):
            return ""
        if source or attachment or ctx.message.attachments:
            return await self._resolve_effect_media(
                ctx, source, attachment, scan_messages=False
            )
        ref = ctx.message.reference
        if ref and ref.message_id:
            try:
                replied = ref.resolved or await ctx.fetch_message(ref.message_id)
            except discord.HTTPException:
                return ""
            return await MediaConverter().message_media(ctx, replied) or ""
        return ""

    # Keep one callback per command so help, aliases and cooldowns work normally.
    for _effect in sorted(studio.SPECS.keys() - studio.LEGACY - {"ascii", "wordcloud"}):
        locals()["studio_" + _effect] = _studio_command(_effect)
    studio_ascii = _studio_command("ascii")
    studio_ascii_export = _studio_command(
        "asciiimage", name="image", parent=studio_ascii
    )
    studio_wordcloud = _studio_command("wordcloud")
    studio_user_cloud = _studio_command(
        "wordcloud", name="user", parent=studio_wordcloud
    )
    for _shape in ("hexagon", "rounded", "polygon"):
        locals()["studio_crop_" + _shape] = _studio_command(
            "crop" + _shape,
            name=_shape,
            parent=crop_group,
            aliases=("nft",) if _shape == "hexagon" else (),
        )

    async def _studio(self, ctx: Context, effect: str, argument: str) -> None:
        source, options = _studio_arguments(effect, argument, direct=True)
        await self._apply_extra(ctx, effect, source, options)

    async def _studio_variant(self, ctx: Context, effect: str, argument: str) -> bool:
        target, args = studio.variant(effect, argument)
        if target != effect or (
            effect in studio.LEGACY and studio.ramp_requested(argument)
        ):
            await self._studio(ctx, target, args)
            return True
        return False

    async def _render_studio(
        self, ctx: Context, data: bytes, effect: str, options: dict[str, Any]
    ) -> EffectResult:
        opts = studio.settings(effect, options)
        second_data = None
        if effect == "wordcloud":
            if opts.get("_target") and not opts["user"]:
                opts["user"] = str(ctx.author.id)
            opts["_counts"] = await studio.wordcloud.frequencies(ctx, opts)
        elif effect == "recaption":
            stripped = await render_image_effect(data, "removecaption")
            return await self._run_pipeline_special_effect(
                ctx, stripped.data, "caption", {"text": opts["text"]}
            )
        elif effect == "lut":
            cube = next(
                (
                    a
                    for a in ctx.message.attachments
                    if a.filename.casefold().endswith(".cube")
                ),
                None,
            )
            if cube:
                if cube.size > studio.visual.MAX_CUBE_BYTES:
                    raise ValueError("Use a .cube file up to 12 MB.")
                opts["lut_data"] = await cube.read()
        elif effect in studio.SECOND:
            second = opts["second"]
            attachments = [
                a
                for a in ctx.message.attachments
                if not a.filename.lower().endswith(".cube")
            ][opts.get("_skip", 1) :]
            if second or attachments:
                url = (
                    (await self._resolve_effect_media(ctx, second, scan_messages=False))
                    if second
                    else attachments[0].url
                )
                second_data = await self._fetch_effect_media(ctx, url)
                if len(data) + len(second_data) > 60 * 1024**2:
                    raise ValueError("Use images totaling at most 60 MB.")
        elif effect == "android":
            probe = await probe_media(data)
            if probe.has_audio and not probe.has_video:
                return await editing.apply(data, effect, opts, [])
        return await studio.apply(data, effect, opts, second_data)

    async def _render_extra(
        self, ctx: Context, data: bytes, effect: str, options: dict[str, Any]
    ) -> EffectResult:
        others = []
        if effect in studio.SPECS:
            return await self._render_studio(ctx, data, effect, options)
        if effect == "datamosh" and options.get("fullrandom"):
            options.setdefault("chance", random_module.randint(20, 85))
            options.setdefault("repeat", random_module.randint(2, 7))
        if effect == "averagecolors":
            try:
                count = (
                    int(options["count"])
                    if "count" in options
                    else random_module.randint(2, 12)
                )
            except ValueError:
                raise ValueError("Choose between 1 and 12 colors.") from None
            palette, _ = await render_average_colors(data, count)
            return palette
        if effect == "compress":
            options["limit"] = compression_limit(ctx, options["size"])
        if effect in {"dvd", "morph", "slideshow"}:
            values = options.get("second", "").split()
            if options.get("sprite"):
                values.insert(0, options["sprite"])
                options["firstbg"] = True
            attachments = ctx.message.attachments[options.get("_skip", 1) :]
            count = len(values) + len(attachments)
            if count > (1 if effect == "morph" else 9):
                raise ValueError(
                    "Morph takes two images; slideshows and DVD take up to ten."
                )
            for index in range(count):
                if index < len(values):
                    url = await self._resolve_effect_media(
                        ctx, values[index], scan_messages=False
                    )
                else:
                    url = attachments[index - len(values)].url
                item = await self._fetch_effect_media(ctx, url)
                if len(data) + sum(map(len, others)) + len(item) > 60 * 1024**2:
                    raise ValueError("Use images totaling at most 60 MB.")
                others.append(item)
        return await editing.apply(data, effect, options, others)

    async def _extra(self, ctx: Context, effect: str, argument: str) -> None:
        source, options = _parse_effect_flags(
            argument, values=EXTRA_EFFECTS[effect], switches=EXTRA_SWITCHES.get(effect)
        )
        tokens = source.split()
        if effect in {"dvd", "morph", "slideshow"}:
            source = tokens.pop(0) if tokens else ""
            options["_skip"] = 0 if source else 1
            options["second"] = " ".join([*tokens, options.get("second", "")])
        elif effect in POSITIONAL:
            media = next(
                (
                    v
                    for v in tokens
                    if v.startswith(("https://", "http://", "<http", "<@", "<:", "<a:"))
                    or TwemojiConverter.is_unicode_emoji(v)
                ),
                None,
            )
            if media:
                tokens.remove(media)
            if tokens:
                options[POSITIONAL[effect]] = " ".join(tokens)
            source = media or ""
        await self._apply_extra(ctx, effect, source, options)

    @media_effect_timeout
    async def _apply_extra(
        self, ctx: Context, effect: str, source: str, options: dict[str, Any]
    ) -> None:
        if effect in studio.GENERATORS:
            url = ""
        elif effect == "typewriter":
            url = await self._typewriter_media(ctx, source, options)
        else:
            url = await self._resolve_effect_media(ctx, source)
        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            try:
                data = await self._fetch_effect_media(ctx, url) if url else b""
                result = await self._render_extra(ctx, data, effect, options)
                if result.filename.endswith(".mp4") and _source_prefers_gif(url):
                    result = await _finalize_pipeline_result(result, url)
            except (ValueError, OSError) as exc:
                raise commands.BadArgument(
                    str(exc)
                    if isinstance(exc, ValueError)
                    else "I couldn't decode that media."
                ) from exc
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                original_size=len(data) if effect == "compress" else None,
            )

    @commands.command(
        name="boomerang", aliases=("seesaw",), extras={"usage": "[media]"}
    )
    async def boomerang_command(self, ctx: Context, *, argument: str = "") -> None:
        """Play a clip forward and backward in a loop."""
        await self._extra(ctx, "boomerang", argument)

    @commands.command(name="freeze", extras={"usage": "[media]"})
    async def freeze_command(self, ctx: Context, *, argument: str = "") -> None:
        """Make an animated GIF play just once."""
        await self._extra(ctx, "freeze", argument)

    @commands.command(name="unfreeze", extras={"usage": "[media]"})
    async def unfreeze_command(self, ctx: Context, *, argument: str = "") -> None:
        """Make an animated GIF loop forever."""
        await self._extra(ctx, "unfreeze", argument)

    @commands.command(name="gifloop", extras={"usage": "[media] <plays>"})
    async def gifloop_command(self, ctx: Context, *, argument: str = "") -> None:
        """Set the number of GIF plays. Use 0 for forever."""
        await self._extra(ctx, "gifloop", argument)

    @commands.command(name="frame", extras={"usage": "[media] [0:01.5|#3]"})
    async def frame_command(self, ctx: Context, *, argument: str = "") -> None:
        """Save a PNG at a timestamp or a GIF frame number like #3."""
        await self._extra(ctx, "frame", argument)

    @commands.command(name="frames", extras={"usage": "[media]"})
    async def frames_command(self, ctx: Context, *, argument: str = "") -> None:
        """Export the individual frames of a short animation or video as a ZIP."""
        await self._extra(ctx, "frames", argument)

    @commands.command(name="rainbow", extras={"usage": "[media] [-speed 1]"})
    async def rainbow_command(self, ctx: Context, *, argument: str = "") -> None:
        """Cycle through the colors of the rainbow."""
        await self._extra(ctx, "rainbow", argument)

    @commands.command(name="shake", extras={"usage": "[media] [-amount 10 -speed 1]"})
    async def shake_command(self, ctx: Context, *, argument: str = "") -> None:
        """Shake an image in a short animated loop."""
        await self._extra(ctx, "shake", argument)

    @commands.command(name="wave", extras={"usage": "[media] [-amount 10 -speed 1]"})
    async def wave_command(self, ctx: Context, *, argument: str = "") -> None:
        """Animate a waving flag distortion."""
        if await self._studio_variant(ctx, "wave", argument):
            return
        await self._extra(ctx, "wave", argument)

    @commands.command(name="ripple", extras={"usage": "[media] [-amount 10 -speed 1]"})
    async def ripple_command(self, ctx: Context, *, argument: str = "") -> None:
        """Animate water ripples spreading from the center."""
        await self._extra(ctx, "ripple", argument)

    @commands.command(name="disintegrate", extras={"usage": "[media] [-speed 1]"})
    async def disintegrate_command(self, ctx: Context, *, argument: str = "") -> None:
        """Break an image into moving particles."""
        await self._extra(ctx, "disintegrate", argument)

    @commands.command(
        name="dvd",
        extras={
            "usage": "[media] [images...] [-sprite <image>] [-size 480x270] [-radius 32] [-speed 1] [-corners|-allcorners] [-spin] [-transparent] [-background <color>] [-fullrandom]"
        },
    )
    async def dvd_command(self, ctx: Context, *, argument: str = "") -> None:
        """Bounce up to ten images along randomized DVD screensaver paths.

        -# -sprite <image>   Use the first image as the backdrop and bounce this one.
        -# -firstbg   Use the first of several attachments as the backdrop.
        -# -background <color> or -transparent   Replace the default black canvas.
        -# -size 480x270   Canvas dimensions. -radius 32 fits the sprite inside 64×64.
        -# -corners or -allcorners   Hit opposite corners or visit all four.
        -# -spin   Rotate the sprite. -speed 1 controls the animation speed.
        -# -fullrandom   Randomize the settings you leave out.
        """
        await self._extra(ctx, "dvd", argument)

    @commands.command(name="jump", extras={"usage": "[media] [-amount 10 -speed 1]"})
    async def jump_command(self, ctx: Context, *, argument: str = "") -> None:
        """Make an image jump with squash and stretch."""
        await self._extra(ctx, "jump", argument)

    @commands.command(
        name="pendulum", extras={"usage": "[media] [-amount 10 -speed 1]"}
    )
    async def pendulum_command(self, ctx: Context, *, argument: str = "") -> None:
        """Swing an image like a pendulum."""
        await self._extra(ctx, "pendulum", argument)

    @commands.command(
        name="typewriter",
        extras={
            "usage": "[media] <text> [-speed 1] [-size 480x270] [-background <color>|-transparent] [-color white] [-fontsize 44] [-outline black] [-outlinewidth 2|-nooutline] [-position center] [-fullrandom]"
        },
    )
    async def typewriter_command(self, ctx: Context, *, argument: str = "") -> None:
        """Type centered text over an image or a tightly cropped transparent canvas.

        -# -background blue or -transparent   Choose a solid or transparent canvas.
        -# -size 480x270   Set the canvas width and height in pixels.
        -# -color white -fontsize 44   Text color and maximum font size.
        -# -outline black -outlinewidth 2   Change the border, or use -nooutline.
        -# -position bottom-left   Use center, an edge or a corner. -top -right also works.
        -# -speed 1   Set typing speed from 0.25 to 4.
        -# -fullrandom   Randomize the settings you leave out.
        """
        await self._extra(ctx, "typewriter", argument)

    @commands.command(name="morph", extras={"usage": "[media] <second> [-speed 1]"})
    async def morph_command(self, ctx: Context, *, argument: str = "") -> None:
        """Morph between two images using motion estimation."""
        await self._extra(ctx, "morph", argument)

    @commands.command(
        name="slideshow", extras={"usage": "[media] [images...] [-speed 1]"}
    )
    async def slideshow_command(self, ctx: Context, *, argument: str = "") -> None:
        """Animate up to ten images in the order supplied."""
        await self._extra(ctx, "slideshow", argument)

    @commands.command(name="compress", extras={"usage": "[media] [size]"})
    async def compress_command(self, ctx: Context, *, argument: str = "") -> None:
        """Fit media to the server upload limit or a specific size, e.g. 8mb."""
        await self._extra(ctx, "compress", argument)

    @commands.command(name="stabilize", extras={"usage": "[media]"})
    async def stabilize_command(self, ctx: Context, *, argument: str = "") -> None:
        """Reduce camera shake in an animated GIF or video."""
        await self._extra(ctx, "stabilize", argument)

    @commands.command(name="normalize", extras={"usage": "[media]"})
    async def normalize_command(self, ctx: Context, *, argument: str = "") -> None:
        """Normalize audio loudness to -16 LUFS."""
        await self._extra(ctx, "normalize", argument)

    @commands.command(name="vhs", extras={"usage": "[media]"})
    async def vhs_command(self, ctx: Context, *, argument: str = "") -> None:
        """Add analog tape noise, color bleed and scanlines."""
        await self._extra(ctx, "vhs", argument)

    @commands.command(name="crt", extras={"usage": "[media]"})
    async def crt_command(self, ctx: Context, *, argument: str = "") -> None:
        """Simulate curved CRT glass and scanlines."""
        await self._extra(ctx, "crt", argument)

    @commands.command(
        name="datamosh", extras={"usage": "[media] [-chance 35] [-repeat 3]"}
    )
    async def datamosh_command(self, ctx: Context, *, argument: str = "") -> None:
        """Repeat motion from earlier frames in a short clip."""
        await self._extra(ctx, "datamosh", argument)

    @commands.command(name="trails", extras={"usage": "[media]"})
    async def trails_command(self, ctx: Context, *, argument: str = "") -> None:
        """Leave fading motion trails on an animation or video."""
        await self._extra(ctx, "trails", argument)

    @commands.command(name="ghost", extras={"usage": "[media]"})
    async def ghost_command(self, ctx: Context, *, argument: str = "") -> None:
        """Blend in delayed frames to create a ghost image."""
        await self._extra(ctx, "ghost", argument)

    @commands.command(
        name="emojify",
        aliases=("efy",),
        extras={"usage": "[background emoji] [foreground emoji] <text>"},
    )
    @media_effect_timeout
    async def emojify_command(self, ctx: Context, *, text: str = "") -> None:
        """Draw text with emojis. The first is the background, the second the letters."""
        try:
            background, foreground, label = emojify.parse(text)
            mask = emojify.layout(label)
            message = emojify.as_message(mask, background, foreground)
            if message:
                await ctx.send(message, allowed_mentions=discord.AllowedMentions.none())
                return
            async with (
                self.bot.operations.media(self.bot.media_semaphore),
                ctx.typing(),
            ):
                assets = await resolve_inline_images(
                    ctx.session, [background, foreground]
                )
                if background not in assets or foreground not in assets:
                    raise ValueError("I couldn't load those emojis. Try another pair.")
                image = await emojify.as_image(
                    mask, assets[background], assets[foreground]
                )
        except ValueError as exc:
            raise commands.BadArgument(str(exc)) from exc
        await ctx.send(file=discord.File(image, filename="emojify.png"))

    @crop_group.command(
        name="rectangle", extras={"usage": "[media] <x,y,width,height>"}
    )
    async def croprectangle_command(self, ctx: Context, *, argument: str = "") -> None:
        """Crop to x,y,width,height measured from the top left."""
        await self._extra(ctx, "croprectangle", argument)

    @crop_group.command(name="ratio", extras={"usage": "[media] <16:9>"})
    async def cropratio_command(self, ctx: Context, *, argument: str = "") -> None:
        """Center-crop media to an aspect ratio without stretching."""
        await self._extra(ctx, "cropratio", argument)

    async def _run_pipeline_special_effect(
        self,
        ctx: Context,
        current_data: bytes,
        effect: str,
        options: dict[str, Any],
        media_probe: MediaProbe | None = None,
    ) -> EffectResult:
        if effect in EXTRA_EFFECTS or effect in studio.SPECS:
            return await self._render_extra(ctx, current_data, effect, options)
        if effect == "globe":
            speed = float(options["speed"])
            axis = str(options.get("axis", "y")).casefold()
            rotation = float(options.get("rotation", 0))
            if not 0.25 <= speed <= 3:
                raise ValueError("Speed must be between 0.25 and 3.")
            if axis not in {"x", "y", "z"}:
                raise ValueError("Rotation axis must be x, y, or z.")
            if not -360 <= rotation <= 360:
                raise ValueError("Rotation must be between -360 and 360 degrees.")
            output = await make_globe(
                current_data,
                speed,
                bool(options["clockwise"]),
                TEMP_MEDIA_MAX_BYTES,
                axis=axis,
                rotation=rotation,
            )
            return EffectResult(output.getvalue(), "globe.gif")

        if effect == "spin3d":
            tilt = float(options["tilt"])
            zoom = float(options["zoom"])
            speed = float(options["speed"])
            if not -360 <= tilt <= 360:
                raise ValueError("Tilt must be between -360 and 360.")
            if not -3 <= zoom <= 3:
                raise ValueError("Zoom must be between -3 and 3.")
            if not 0.25 <= speed <= 3:
                raise ValueError("Speed must be between 0.25 and 3.")
            output = await make_spin3d(
                current_data,
                tilt,
                zoom,
                speed,
                bool(options["clockwise"]),
                TEMP_MEDIA_MAX_BYTES,
            )
            return EffectResult(output.getvalue(), "spin3d.gif")

        if effect == "caption":
            text = str(options["text"]).strip()
            if not text:
                raise ValueError('Caption requires text. Use `-text "your text"`.')
            if len(text) > 1000:
                raise ValueError("Captions are limited to 1,000 characters.")
            inline_images = await resolve_inline_images(ctx.session, [text])
            output, filename = await make_caption(
                current_data,
                text,
                inline_images,
            )
            return EffectResult(output.getvalue(), filename)

        if effect == "speed":
            speed = float(options["speed"])
            _playback_factor(speed)
            media_probe = await probe_media(current_data)
            start = float(options.get("start", 0))
            stop = float(options.get("stop", 0))
            if media_probe.has_video:
                return EffectResult(
                    await _speed_video(
                        current_data,
                        speed,
                        start=start,
                        stop=stop,
                    ),
                    "speed.mp4",
                )
            if media_probe.has_audio:
                return EffectResult(
                    await _speed_audio(
                        current_data,
                        speed,
                        start=start,
                        stop=stop,
                    ),
                    "speed.mp3",
                    displayable=False,
                )
            raise ValueError("Speed requires video, GIF, or audio media.")

        if effect == "meme":
            text = str(options.get("text", "")).strip()
            if not text:
                raise ValueError("Meme requires text.")
            meme_options = options.copy()
            meme_options["text"] = await self._resolve_meme_mentions(
                ctx,
                text,
            )
            meme_options["inline_images"] = await resolve_inline_images(
                ctx.session,
                [str(meme_options["text"])],
            )
            return await render_image_effect(
                current_data,
                "meme",
                **meme_options,
            )

        if effect in {"convert", "togif"}:
            return await convert_media(
                current_data,
                "gif" if effect == "togif" else str(options["format"]),
                gif_limit=upload_limit(ctx),
            )

        if effect == "overlayflag":
            overlay_data = await self._flag_data(ctx, str(options.pop("flag")))
            renderer_options = _renderer_effect_options(effect, options)
            # Explicit flag overlays fill the media by default. Randomized
            # overlays set this to false so their chosen scale and position
            # are respected instead of being overwritten here.
            renderer_options.setdefault("stretch", True)
            return await render_overlay_effect(
                current_data,
                overlay_data,
                **renderer_options,
            )

        if effect == "overlay":
            overlay_source = str(options.pop("overlay")).strip()
            if not overlay_source:
                raise ValueError(
                    "Overlay requires `-overlay` followed by a second "
                    "User/Emoji/Media URL."
                )
            overlay_data = options.pop("_overlay_data", None)
            if (
                not isinstance(overlay_data, bytes)
                and _random_overlay_kind(overlay_source) is not None
            ):
                overlay_data, _ = await self._random_overlay_data(ctx, overlay_source)
            elif not isinstance(overlay_data, bytes):
                overlay_url = await self._resolve_effect_media(
                    ctx,
                    overlay_source,
                    scan_messages=False,
                )
                overlay_data = await self._fetch_effect_media(ctx, overlay_url)
            renderer_options = _renderer_effect_options("overlay", options)
            renderer_options["overlay_audio"] = not bool(
                renderer_options.pop("no_audio", False)
            )
            return await render_overlay_effect(
                current_data,
                overlay_data,
                **renderer_options,
            )

        if effect == "audioreplace":
            audio_source = str(options.pop("audio")).strip()
            if not audio_source:
                raise ValueError(
                    "Audio replace requires `-audio` followed by a second "
                    "User/Emoji/Media URL."
                )
            audio_url = await self._resolve_effect_media(
                ctx,
                audio_source,
                scan_messages=False,
            )
            audio_data = await self._fetch_effect_media(ctx, audio_url)
            return await render_video_effect(
                current_data,
                effect,
                second_data=audio_data,
            )

        if effect == "audiooverlay":
            audio_source = str(options.pop("audio")).strip()
            if not audio_source:
                raise ValueError(
                    "Audio overlay requires `-audio` followed by another "
                    "User/Emoji/Media URL."
                )
            audio_url = await self._resolve_effect_media(
                ctx,
                audio_source,
                scan_messages=False,
            )
            audio_data = await self._fetch_effect_media(ctx, audio_url)
            return await render_video_effect(
                current_data,
                effect,
                second_data=audio_data,
                media_probe=media_probe,
                **options,
            )

        if effect == "soundeffect":
            try:
                selected = find_audio_effect(str(options.pop("effect", "random")))
            except ValueError as error:
                raise ValueError(str(error)) from error
            audio_data = audio_effect_data(selected.id)
            return await render_video_effect(
                current_data,
                effect,
                second_data=audio_data,
                media_probe=media_probe,
                **options,
            )

        if effect == "text":
            text = str(options.get("text", "")).strip()
            if not text:
                raise ValueError("Text cannot be empty.")
            options["inline_images"] = await resolve_inline_images(ctx.session, [text])
            return await render_text_effect(current_data, **options)

        if effect == "combine":
            second_source = str(options.pop("second", "")).strip()
            if not second_source:
                raise ValueError(
                    "Combine requires `-second` followed by another "
                    "User/Emoji/Media URL."
                )
            second_url = await self._resolve_effect_media(
                ctx,
                second_source,
                scan_messages=False,
            )
            second_data = await self._fetch_effect_media(ctx, second_url)
            return await render_combine_effect(
                current_data,
                second_data,
                **options,
            )

        raise ValueError(f"{effect} is not supported in pipelines.")

    async def _run_effect_pipeline(
        self,
        ctx: Context,
        pipeline: str,
        *,
        source: str = "",
        attachment: discord.Attachment | None = None,
    ) -> None:
        parsed_source, effects, skipped = _parse_effect_pipeline(pipeline)
        if (
            attachment
            and attachment.filename.lower().endswith(".cube")
            and any(effect == "lut" for effect, _ in effects)
        ):
            # /run can use an attached grade with the image supplied as a URL.
            attachment = None
        progress = _RunProgress(ctx, len(effects))
        source = source or parsed_source
        if effects and studio.generator(*effects[0]):
            media_url = ""
        elif effects and effects[0][0] == "typewriter":
            media_url = await self._typewriter_media(
                ctx, source, effects[0][1], attachment
            )
        else:
            media_url = await self._resolve_effect_media(
                ctx,
                source,
                attachment,
                gif_only=any(effect in {"globe", "spin3d"} for effect, _ in effects),
            )
        started = time.monotonic()
        async with self.bot.operations.media(self.bot.media_semaphore), ctx.typing():
            current_data = (
                await self._fetch_effect_media(ctx, media_url) if media_url else b""
            )
            try:
                media_probe = await probe_media(current_data) if current_data else None
            except ValueError:
                media_probe = None
            is_image, media_animated = _image_animation_state(current_data)
            media_is_video = bool(
                media_probe
                and getattr(media_probe, "has_video", False)
                and not is_image
            )
            result: EffectResult | None = None
            completed: list[str] = []
            adjustments: list[str] = []
            used_sound_effect_ids: set[int] = set()
            pending_sound_effects: list[
                tuple[str, AudioEffect, bytes, dict[str, Any], list[str]]
            ] = []

            pending_frame: Image.Image | None = None
            pending_effect = ""

            async def flush_image() -> None:
                nonlocal pending_frame, result, current_data, media_probe
                if pending_frame is None:
                    return
                result = await encode_still(pending_frame, pending_effect)
                pending_frame = None
                current_data = result.data
                media_probe = None

            async def flush_sound_effects() -> None:
                nonlocal current_data, result, media_probe
                nonlocal is_image, media_animated, media_is_video
                if not pending_sound_effects:
                    return
                entries = list(pending_sound_effects)
                pending_sound_effects.clear()
                labels = [entry[0] for entry in entries]
                try:
                    async with asyncio.timeout(MEDIA_EFFECT_TIMEOUT):
                        result = await render_sound_effect_batch(
                            current_data,
                            [
                                (data, selected.duration, options)
                                for _, selected, data, options, _ in entries
                            ],
                            media_probe=media_probe,
                        )
                except TimeoutError:
                    skipped.extend(
                        f"{label} (took longer than 60 seconds)" for label in labels
                    )
                    return
                except ValueError as error:
                    skipped.extend(f"{label} ({error})" for label in labels)
                    return

                current_data = result.data
                try:
                    media_probe = await probe_media(current_data)
                except ValueError:
                    media_probe = None
                is_image, media_animated = _image_animation_state(current_data)
                media_is_video = bool(
                    media_probe
                    and getattr(media_probe, "has_video", False)
                    and not is_image
                )
                completed.extend(labels)
                for *_, notes in entries:
                    adjustments.extend(notes)

            for step, (requested_effect, requested_options) in enumerate(
                effects,
                start=1,
            ):
                effect, label, options = _resolve_pipeline_random_effects(
                    [(requested_effect, requested_options)],
                    allow_audio=bool(media_probe and media_probe.has_audio),
                    # Pillow images do not expose a video stream through the
                    # media probe, but they are still valid visual inputs. Video
                    # files can use the same image effects through ffmpeg.
                    allow_visual=is_image
                    or media_probe is None
                    or bool(getattr(media_probe, "has_video", True)),
                    media_duration=float(getattr(media_probe, "duration", 0.0)),
                    media_animated=media_animated,
                    media_is_video=media_is_video,
                )[0]
                engine = PIPELINE_EFFECTS[effect][0]
                if effect in studio.LEGACY and any(
                    options.get(k) for k in ("loop", "animate", "reverse", "fullrandom")
                ):
                    engine = "special"
                if effect in {"dvd", "morph", "slideshow", *studio.SECOND}:
                    options["_skip"] = 0 if source and not attachment else 1
                normalized_options, normalized_notes = _normalize_effect_options(
                    effect,
                    options,
                    media_duration=float(getattr(media_probe, "duration", 0.0)),
                )
                if effect == "overlay" and bool(
                    normalized_options.pop("fullrandom", False)
                ):
                    _randomize_overlay_options(
                        normalized_options,
                        random_module.SystemRandom(),
                    )
                if effect == "overlayflag":
                    self._validate_flag_media(
                        str(normalized_options.get("flag", "")),
                        source or parsed_source,
                        media_url,
                    )
                chainable = engine == "image" and effect in CHAINABLE_STILLS
                if not chainable:
                    await flush_image()
                if effect == "soundeffect":
                    try:
                        selected = _select_pipeline_sound_effect(
                            str(normalized_options.get("effect", "random")),
                            used_sound_effect_ids,
                        )
                    except ValueError as error:
                        skipped.append(f"{label} ({error})")
                        continue
                    used_sound_effect_ids.add(selected.id)
                    normalized_options["effect"] = str(selected.id)
                    label = f"{label}: {selected.display_name}"
                    progress.update(step, label)
                    audio_data = audio_effect_data(selected.id)
                    pending_sound_effects.append(
                        (
                            label,
                            selected,
                            audio_data,
                            normalized_options.copy(),
                            normalized_notes,
                        )
                    )
                    continue
                await flush_sound_effects()
                progress.update(step, label)
                random_overlay_label: str | None = None
                try:
                    if effect == "overlay":
                        overlay_source = str(
                            normalized_options.get("overlay", "")
                        ).strip()
                        if _random_overlay_kind(overlay_source) is not None:
                            (
                                normalized_options["_overlay_data"],
                                random_overlay_label,
                            ) = await self._random_overlay_data(
                                ctx,
                                overlay_source,
                            )
                    async with asyncio.timeout(MEDIA_EFFECT_TIMEOUT):
                        if chainable and is_image and not media_animated:
                            pending_frame = await render_still_step(
                                pending_frame
                                if pending_frame is not None
                                else current_data,
                                effect,
                                _renderer_effect_options(effect, normalized_options),
                            )
                            pending_effect = effect
                            completed.append(label)
                            adjustments.extend(normalized_notes)
                            continue
                        if engine == "special":
                            result = await self._run_pipeline_special_effect(
                                ctx,
                                current_data,
                                effect,
                                normalized_options.copy(),
                                media_probe,
                            )
                        elif engine == "video":
                            result = await render_video_effect(
                                current_data,
                                effect,
                                media_probe=media_probe,
                                **_renderer_effect_options(
                                    effect,
                                    normalized_options,
                                ),
                            )
                        else:
                            result = await render_image_effect(
                                current_data,
                                effect,
                                **_renderer_effect_options(
                                    effect,
                                    normalized_options,
                                ),
                            )
                except TimeoutError:
                    skipped.append(f"{label} (took longer than 60 seconds)")
                    continue
                except ValueError as error:
                    skipped.append(f"{label} ({error})")
                    continue
                current_data = result.data
                try:
                    media_probe = await probe_media(current_data)
                except ValueError:
                    media_probe = None
                is_image, media_animated = _image_animation_state(current_data)
                media_is_video = bool(
                    media_probe
                    and getattr(media_probe, "has_video", False)
                    and not is_image
                )
                if random_overlay_label is not None:
                    label = _random_overlay_display(random_overlay_label)
                completed.append(label)
                adjustments.extend(normalized_notes)

            await flush_sound_effects()
            await flush_image()

            if result is None:
                detail = "; ".join(skipped) or "no compatible effects"
                raise commands.BadArgument(
                    f"None of the effects could be applied: {detail}"
                )
            if result.filename not in {
                "frame.png",
                "frames.zip",
                "emoji.png",
                "ascii.txt",
            }:
                result = await _finalize_pipeline_result(result, media_url)

            note_parts = [f"Applied: {', '.join(completed)}"]
            if skipped:
                note_parts.append(f"Skipped: {'; '.join(skipped)}")
            if adjustments:
                note_parts.append("; ".join(adjustments))
            progress.close()
            await self._send_effect_result(
                ctx,
                result,
                started=started,
                note=" | ".join(note_parts),
            )
        progress.close()

    @commands.command(
        name="run",
        aliases=("effectrun",),
        extras={
            "usage": ("<media> <effect> [effect flags] <effect> [effect flags] ...")
        },
    )
    async def run_effects(self, ctx: Context, *, pipeline: str) -> None:
        """Run several effects on a User/Emoji/Media URL.

        Each effect keeps its normal flags. Effects that cannot process the
        current result are skipped and listed under the finished file. Up to
        67 effects can run in one pipeline.
        """
        await self._run_effect_pipeline(ctx, pipeline)

    @app_commands.command(name="run")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        effects="Effects and flags in the order they should run",
        media=MEDIA_INPUT_DESCRIPTION,
        attachment="Attach the media to process",
    )
    async def run_effects_app(
        self,
        interaction: discord.Interaction["Fishie"],
        effects: str,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Run several effects on media."""
        ctx = cast("Context", await self.bot.get_context(interaction))
        await self._run_effect_pipeline(
            ctx,
            effects,
            source=media or "",
            attachment=attachment,
        )

    async def _application_effect(
        self,
        ctx: Context,
        effect: str,
        media: str | None,
        attachment: discord.Attachment | None,
        **options: Any,
    ) -> None:
        await self._apply_image_effect(
            ctx,
            effect,
            source=media or "",
            attachment=attachment,
            **options,
        )

    @commands.group(
        name="effect-2",
        aliases=("effects-2", "effect2", "effects2"),
        invoke_without_command=True,
    )
    async def effect_2(self, ctx: Context) -> None:
        """Apply additional effects to a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @effect_2.command(name="fade-in")
    async def effect_2_fade_in(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        duration: float = 1.0,
    ) -> None:
        """Fade a User/Emoji/Media URL in from transparent or black."""
        await self._application_effect(
            ctx, "fadein", media, attachment, duration=duration
        )

    @effect_2.command(name="fade-out")
    async def effect_2_fade_out(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        duration: float = 1.0,
    ) -> None:
        """Fade a User/Emoji/Media URL out to transparent or black."""
        await self._application_effect(
            ctx, "fadeout", media, attachment, duration=duration
        )

    @effect_2.command(name="lag")
    async def effect_2_lag(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: int = 4,
        method: Literal["random", "freeze", "stutter", "drop", "jitter"] = "random",
        multi: bool = False,
    ) -> None:
        """Make a User/Emoji/Media URL lag at randomized moments."""
        await self._application_effect(
            ctx,
            "lag",
            media,
            attachment,
            amount=amount,
            method=method,
            multi=multi,
        )

    @effect_2.command(name="shuffle")
    async def effect_2_shuffle(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Shuffle the frame order of a User/Emoji/Media URL."""
        await self._application_effect(ctx, "shuffle", media, attachment)

    @effect_2.command(name="tint")
    async def effect_2_tint(
        self,
        ctx: Context,
        color: str = "#5865f2",
        amount: float = 0.35,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Tint a User/Emoji/Media URL with a CSS color or hex value."""
        await self._application_effect(
            ctx,
            "tint",
            media,
            attachment,
            color=color,
            amount=amount,
        )

    @effect_2.command(name="implode")
    async def effect_2_implode(
        self,
        ctx: Context,
        strength: float = 0.5,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Pull a User/Emoji/Media URL inward toward its center."""
        await self._application_effect(
            ctx, "implode", media, attachment, strength=strength
        )

    @effect_2.command(name="explode")
    async def effect_2_explode(
        self,
        ctx: Context,
        strength: float = 0.5,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Push a User/Emoji/Media URL outward from its center."""
        await self._application_effect(
            ctx, "explode", media, attachment, strength=strength
        )

    @effect_2.command(name="sharpen")
    async def effect_2_sharpen(
        self,
        ctx: Context,
        amount: float = 2.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Sharpen a User/Emoji/Media URL."""
        await self._application_effect(ctx, "sharpen", media, attachment, amount=amount)

    @effect_2.command(name="legoify")
    async def effect_2_legoify(
        self,
        ctx: Context,
        size: int = 12,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Turn a User/Emoji/Media URL into Lego-like blocks."""
        await self._application_effect(ctx, "legoify", media, attachment, size=size)

    @effect_2.command(name="bounce")
    async def effect_2_bounce(
        self,
        ctx: Context,
        amount: float = 20.0,
        speed: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Bounce a User/Emoji/Media URL in an animated loop."""
        await self._application_effect(
            ctx,
            "bounce",
            media,
            attachment,
            amount=amount,
            speed=speed,
        )

    @effect_2.command(name="fisheye")
    async def effect_2_fisheye(
        self,
        ctx: Context,
        strength: float = 0.65,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Apply a fisheye distortion to a User/Emoji/Media URL."""
        await self._application_effect(
            ctx, "fisheye", media, attachment, strength=strength
        )

    @effect_2.command(name="sepia")
    async def effect_2_sepia(
        self,
        ctx: Context,
        amount: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Apply a sepia effect to a User/Emoji/Media URL."""
        await self._application_effect(ctx, "sepia", media, attachment, amount=amount)

    @effect_2.command(name="pixelate")
    async def effect_2_pixelate(
        self,
        ctx: Context,
        size: int = 12,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Pixelate a User/Emoji/Media URL."""
        await self._application_effect(ctx, "pixelate", media, attachment, size=size)

    @effect_2.command(name="slide-in")
    async def effect_2_slide_in(
        self,
        ctx: Context,
        direction: Literal["left", "right", "up", "down"] = "left",
        duration: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Slide a User/Emoji/Media URL into frame."""
        await self._application_effect(
            ctx,
            "slidein",
            media,
            attachment,
            direction=direction,
            duration=duration,
        )

    @effect_2.command(name="slide-out")
    async def effect_2_slide_out(
        self,
        ctx: Context,
        direction: Literal["left", "right", "up", "down"] = "left",
        duration: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Slide a User/Emoji/Media URL out of frame."""
        await self._application_effect(
            ctx,
            "slideout",
            media,
            attachment,
            direction=direction,
            duration=duration,
        )

    @effect_2.command(name="vignette")
    async def effect_2_vignette(
        self,
        ctx: Context,
        amount: float = 0.65,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Darken the edges of a User/Emoji/Media URL."""
        await self._application_effect(
            ctx, "vignette", media, attachment, amount=amount
        )

    @effect_2.command(name="resize")
    async def effect_2_resize(
        self,
        ctx: Context,
        scale: float = 1.0,
        ratio: str = "",
        size: str = "",
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Resize a User/Emoji/Media URL."""
        await self._application_effect(
            ctx,
            "resize",
            media,
            attachment,
            scale=scale,
            ratio=ratio,
            size=size,
        )

    @effect_2.command(name="distort")
    async def effect_2_distort(
        self,
        ctx: Context,
        amount: float = 0.25,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Shear and distort a User/Emoji/Media URL."""
        await self._application_effect(ctx, "distort", media, attachment, amount=amount)

    @effect_2.command(name="grain")
    async def effect_2_grain(
        self,
        ctx: Context,
        amount: float = 20.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Add monochrome grain to a User/Emoji/Media URL."""
        await self._application_effect(ctx, "grain", media, attachment, amount=amount)

    @effect_2.command(name="rotate")
    async def effect_2_rotate(
        self,
        ctx: Context,
        degrees: float = 90.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Rotate a User/Emoji/Media URL by a number of degrees."""
        await self._application_effect(
            ctx, "rotate", media, attachment, degrees=degrees
        )

    @effect_2.command(name="noise")
    async def effect_2_noise(
        self,
        ctx: Context,
        amount: float = 20.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Add colored noise to a User/Emoji/Media URL."""
        await self._application_effect(ctx, "noise", media, attachment, amount=amount)

    @effect_2.command(name="brightness")
    async def effect_2_brightness(
        self,
        ctx: Context,
        amount: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Adjust the brightness of a User/Emoji/Media URL."""
        await self._application_effect(
            ctx, "brightness", media, attachment, amount=amount
        )

    @effect_2.command(name="contrast")
    async def effect_2_contrast(
        self,
        ctx: Context,
        amount: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Adjust the contrast of a User/Emoji/Media URL."""
        await self._application_effect(
            ctx, "contrast", media, attachment, amount=amount
        )

    @effect_2.command(name="saturation")
    async def effect_2_saturation(
        self,
        ctx: Context,
        amount: float = 1.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Adjust the saturation of a User/Emoji/Media URL."""
        await self._application_effect(
            ctx, "saturation", media, attachment, amount=amount
        )

    @effect_2.command(name="exposure")
    async def effect_2_exposure(
        self,
        ctx: Context,
        stops: float = 0.0,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Adjust the exposure of a User/Emoji/Media URL."""
        await self._application_effect(ctx, "exposure", media, attachment, stops=stops)

    @commands.group(
        name="effect-3",
        aliases=("effects-3", "effect3", "effects3"),
        invoke_without_command=True,
    )
    async def effect_3(self, ctx: Context) -> None:
        """Apply more effects to a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @effect_3.command(name="text")
    async def effect_3_text(
        self,
        ctx: Context,
        text: str,
        font: str = "Roboto",
        size: commands.Range[int, 8, 512] = 48,
        position: str = "center",
        color: str = "#ffffff",
        style: str = "outline",
        bold: bool = False,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Add styled Unicode and emoji text to a User/Emoji/Media URL."""
        await self._apply_text_effect(
            ctx,
            source=media or "",
            attachment=attachment,
            text=text,
            font=font,
            size=size,
            position=position,
            color=color,
            style=style,
            bold=bold,
        )

    @effect_3.command(name="combine")
    async def effect_3_combine(
        self,
        ctx: Context,
        position: Literal["top", "bottom", "left", "right"] = "right",
        mode: Literal["resize", "stretch", "original"] = "resize",
        audio: Literal["mix", "first", "second", "none"] = "mix",
        media: str | None = None,
        second_media: str | None = None,
        attachment: discord.Attachment | None = None,
        second_attachment: discord.Attachment | None = None,
    ) -> None:
        """Combine two User/Emoji/Media URLs on one extended canvas."""
        await self._apply_combine_effect(
            ctx,
            source=media or "",
            second_source=second_media or "",
            attachment=attachment,
            second_attachment=second_attachment,
            position=position,
            mode=mode,
            audio=audio,
        )

    @effect_3.command(name="hallway")
    async def effect_3_hallway(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Animate a User/Emoji/Media URL into a hallway effect."""
        await self._application_effect(ctx, "hallway", media, attachment)

    @effect_3.command(name="parallax")
    async def effect_3_parallax(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        speed: float = 1.0,
    ) -> None:
        """Add a moving parallax effect to a User/Emoji/Media URL."""
        await self._application_effect(
            ctx,
            "parallax",
            media,
            attachment,
            speed=speed,
        )

    @effect_3.command(name="huerotate")
    async def effect_3_huerotate(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        degrees: float = 180.0,
    ) -> None:
        """Rotate the colors of a User/Emoji/Media URL."""
        await self._application_effect(
            ctx,
            "huerotate",
            media,
            attachment,
            degrees=degrees,
        )

    @effect_3.command(name="zoom")
    async def effect_3_zoom(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 2.0,
        forever: bool = False,
    ) -> None:
        """Zoom a User/Emoji/Media URL, optionally looping forever."""
        await self._application_effect(
            ctx,
            "zoom",
            media,
            attachment,
            amount=amount,
            forever=forever,
        )

    @effect_3.command(name="squishy")
    async def effect_3_squishy(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 0.18,
    ) -> None:
        """Make a User/Emoji/Media URL pulse and squash."""
        await self._application_effect(
            ctx,
            "squishy",
            media,
            attachment,
            amount=amount,
        )

    @effect_3.command(name="glitch")
    async def effect_3_glitch(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 12.0,
    ) -> None:
        """Add a glitch effect to a User/Emoji/Media URL."""
        await self._application_effect(
            ctx,
            "glitch",
            media,
            attachment,
            amount=amount,
        )

    @effect_3.command(name="tremble")
    async def effect_3_tremble(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 8.0,
    ) -> None:
        """Make a User/Emoji/Media URL tremble."""
        await self._application_effect(
            ctx,
            "tremble",
            media,
            attachment,
            amount=amount,
        )

    @effect_3.command(name="quilt")
    async def effect_3_quilt(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        tiles: int = 3,
    ) -> None:
        """Turn a User/Emoji/Media URL into a tiled quilt."""
        await self._application_effect(
            ctx,
            "quilt",
            media,
            attachment,
            tiles=tiles,
        )

    @effect_3.group(name="remove", invoke_without_command=True)
    async def effect_3_remove(self, ctx: Context) -> None:
        """Remove bars or captions from a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @effect_3_remove.command(name="bars")
    async def effect_3_remove_bars(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Remove black bars from a User/Emoji/Media URL."""
        await self._application_effect(ctx, "removebars", media, attachment)

    @effect_3_remove.command(name="caption")
    async def effect_3_remove_caption(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Remove caption bars from a User/Emoji/Media URL."""
        await self._application_effect(ctx, "removecaption", media, attachment)

    @effect_3_remove.command(name="outro-tiktok")
    async def effect_3_remove_outro_tiktok(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Detect and remove a TikTok outro from a video."""
        await self._apply_video_effect(
            ctx,
            "removeoutrotiktok",
            source=media or "",
            attachment=attachment,
        )

    @effect_3_remove.command(name="outro-reels")
    async def effect_3_remove_outro_reels(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Detect and remove an Instagram Reels outro from a video."""
        await self._apply_video_effect(
            ctx,
            "removeoutroreels",
            source=media or "",
            attachment=attachment,
        )

    @effect_3.command(name="enlarge")
    async def effect_3_enlarge(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 2.0,
    ) -> None:
        """Enlarge a User/Emoji/Media URL with a preset scale."""
        await self._application_effect(
            ctx,
            "enlarge",
            media,
            attachment,
            amount=amount,
        )

    @effect_3.command(name="falsecolor")
    async def effect_3_falsecolor(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Apply a false-color palette to a User/Emoji/Media URL."""
        await self._application_effect(ctx, "falsecolor", media, attachment)

    @effect_3.command(name="watercolor")
    async def effect_3_watercolor(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Give a User/Emoji/Media URL a watercolor look."""
        await self._application_effect(ctx, "watercolor", media, attachment)

    @effect_3.command(name="oilpaint")
    async def effect_3_oilpaint(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Give a User/Emoji/Media URL an oil-paint look."""
        await self._application_effect(ctx, "oilpaint", media, attachment)

    @effect_3.command(name="random")
    async def effect_3_random(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Apply a random compatible effect to a User/Emoji/Media URL."""
        chosen = _random_effect_choices(1)[0]
        await self._apply_image_effect(
            ctx,
            chosen,
            source=media or "",
            attachment=attachment,
            note=f"Applied: random ({chosen})",
        )

    @effect_3.command(name="meme")
    async def effect_3_meme(
        self,
        ctx: Context,
        text: str,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        scale: str | None = None,
    ) -> None:
        """Add impact-style text to a User/Emoji/Media URL."""
        options: dict[str, Any] = {"text": text}
        if scale:
            top_scale, bottom_scale = _parse_meme_scale_values(
                scale.replace(",", " ").split()
            )
            options["scale_top"] = top_scale
            if len(scale.replace(",", " ").split()) == 2:
                options["scale_bottom"] = bottom_scale
        await self._application_effect(
            ctx,
            "meme",
            media,
            attachment,
            **options,
        )

    @commands.group(
        name="effect",
        aliases=(
            "effects",
            "image-effect",
            "imageeffect",
            "video-effect",
            "videoeffect",
        ),
        invoke_without_command=True,
    )
    async def image_effect(self, ctx: Context) -> None:
        """Apply an effect to a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @image_effect.command(name="globe")
    async def image_effect_globe(
        self,
        ctx: Context,
        media: Optional[str] = None,
        attachment: Optional[discord.Attachment] = None,
        speed: float = 1.0,
        axis: Literal["x", "y", "z"] = "y",
        rotation: float = 0.0,
        clockwise: bool = False,
    ) -> None:
        """Wrap a User/Emoji/Media URL around a rotating globe."""
        source = media or (attachment.url if attachment else "")
        argument = f"{source} -speed {speed:g} -axis {axis} -rotation {rotation:g}"
        if clockwise:
            argument += " -clockwise"
        await self._globe_effect(ctx, argument=argument.strip())

    @image_effect.command(name="spin3d")
    async def image_effect_spin3d(
        self,
        ctx: Context,
        media: Optional[str] = None,
        attachment: Optional[discord.Attachment] = None,
        tilt: float = 15.0,
        zoom: float = 1.5,
        speed: float = 1.0,
        clockwise: bool = False,
    ) -> None:
        """Spin a User/Emoji/Media URL in 3D space."""
        source = media or (attachment.url if attachment else "")
        argument = f"{source} -tilt {tilt:g} -zoom {zoom:g} -speed {speed:g}"
        if clockwise:
            argument += " -clockwise"
        await self._spin3d_effect(ctx, argument=argument.strip())

    @image_effect.command(name="caption")
    async def image_effect_caption(
        self,
        ctx: Context,
        text: str = "",
        media: Optional[str] = None,
        user: Optional[discord.User] = None,
        attachment: Optional[discord.Attachment] = None,
    ) -> None:
        """Add a caption to a User/Emoji/Media URL."""
        await self._caption_effect(
            ctx,
            text=text,
            media=media,
            user=user,
            attachment=attachment,
        )

    @image_effect.command(name="speed")
    async def image_effect_speed(
        self,
        ctx: Context,
        speed: float = 2.0,
        media: Optional[str] = None,
        attachment: Optional[discord.Attachment] = None,
        start: float = 0.0,
        stop: float = 0.0,
    ) -> None:
        """Change the playback speed of a User/Emoji/Media URL."""
        source = media or (attachment.url if attachment else "")
        input_value = (
            f"{source} -speed {speed:g} -start {start:g} -stop {stop:g}".strip()
        )
        await self._speed_effect(ctx, input=input_value)

    @image_effect.command(name="invert")
    async def image_effect_invert(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        preserve_transparency: bool = False,
    ) -> None:
        """Invert the colors of a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "invert",
            source=media or "",
            attachment=attachment,
            preserve_transparency=preserve_transparency,
        )

    @image_effect.command(name="average-colors")
    async def image_effect_average_colors(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Create a labeled palette from a still image."""
        await self._average_colors_effect(
            ctx, source=media or "", attachment=attachment
        )

    @image_effect.command(name="spin")
    async def image_effect_spin(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        speed: float = 1.0,
        clockwise: bool = False,
    ) -> None:
        """Rotate a User/Emoji/Media URL in a flat animated loop."""
        await self._apply_image_effect(
            ctx,
            "spin",
            source=media or "",
            attachment=attachment,
            speed=speed,
            clockwise=clockwise,
        )

    @image_effect.command(name="magik")
    async def image_effect_magik(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        strength: float = 20.0,
    ) -> None:
        """Distort a User/Emoji/Media URL with a liquid effect."""
        await self._apply_image_effect(
            ctx,
            "magik",
            source=media or "",
            attachment=attachment,
            strength=strength,
        )

    @image_effect.command(name="amagik")
    async def image_effect_amagik(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        strength: float = 20.0,
        speed: float = 1.0,
    ) -> None:
        """Animate a liquid distortion over a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "gifmagik",
            source=media or "",
            attachment=attachment,
            strength=strength,
            speed=speed,
        )

    @image_effect.command(name="flip")
    async def image_effect_flip(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        direction: Literal["horizontal", "vertical"] = "horizontal",
    ) -> None:
        """Flip a User/Emoji/Media URL horizontally or vertically."""
        await self._apply_image_effect(
            ctx,
            "flip",
            source=media or "",
            attachment=attachment,
            direction=direction,
        )

    @image_effect.command(name="cube")
    async def image_effect_cube(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        speed: float = 1.0,
        axis: Literal["x", "y", "z"] = "y",
        rotation: float = 0.0,
        clockwise: bool = False,
    ) -> None:
        """Wrap a User/Emoji/Media URL around a rotating cube."""
        await self._apply_image_effect(
            ctx,
            "cube",
            source=media or "",
            attachment=attachment,
            speed=speed,
            axis=axis,
            rotation=rotation,
            clockwise=clockwise,
        )

    @image_effect.command(name="pyramid")
    async def image_effect_pyramid(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        speed: float = 1.0,
        axis: Literal["x", "y", "z"] = "y",
        rotation: float = 0.0,
        clockwise: bool = False,
    ) -> None:
        """Wrap a User/Emoji/Media URL around a rotating pyramid."""
        await self._apply_image_effect(
            ctx,
            "pyramid",
            source=media or "",
            attachment=attachment,
            speed=speed,
            axis=axis,
            rotation=rotation,
            clockwise=clockwise,
        )

    @image_effect.command(name="blur")
    async def image_effect_blur(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        radius: float = 5.0,
        blur_type: Literal["gaussian", "box", "motion"] = "gaussian",
        position: str = "",
        shape: Literal["square", "circle", "triangle"] = "square",
    ) -> None:
        """Blur a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "blur",
            source=media or "",
            attachment=attachment,
            radius=radius,
            blur_type=blur_type,
            position=position,
            shape=shape,
        )

    @image_effect.command(name="deepfry")
    async def image_effect_deepfry(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        intensity: float = 1.0,
        preserve_transparency: bool = False,
    ) -> None:
        """Deep-fry a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "deepfry",
            source=media or "",
            attachment=attachment,
            intensity=intensity,
            preserve_transparency=preserve_transparency,
        )

    @image_effect.command(name="grayscale")
    async def image_effect_grayscale(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        preserve_transparency: bool = False,
    ) -> None:
        """Convert a User/Emoji/Media URL to grayscale."""
        await self._apply_image_effect(
            ctx,
            "grayscale",
            source=media or "",
            attachment=attachment,
            preserve_transparency=preserve_transparency,
        )

    @image_effect.command(name="jpeg")
    async def image_effect_jpeg(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        quality: int = 8,
    ) -> None:
        """Make a User/Emoji/Media URL look heavily JPEG-compressed."""
        await self._apply_image_effect(
            ctx,
            "jpeg",
            source=media or "",
            attachment=attachment,
            quality=quality,
        )

    @image_effect.command(name="swirl")
    async def image_effect_swirl(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        strength: float = 180.0,
    ) -> None:
        """Swirl a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "swirl",
            source=media or "",
            attachment=attachment,
            strength=strength,
        )

    @image_effect.command(name="aswirl")
    async def image_effect_aswirl(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        strength: float = 180.0,
        speed: float = 1.0,
    ) -> None:
        """Wind up a swirl across a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "gifswirl",
            source=media or "",
            attachment=attachment,
            strength=strength,
            speed=speed,
        )

    @image_effect.command(name="wiggle")
    async def image_effect_wiggle(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: float = 8.0,
        speed: float = 1.0,
    ) -> None:
        """Make a User/Emoji/Media URL wiggle."""
        await self._apply_image_effect(
            ctx,
            "wiggle",
            source=media or "",
            attachment=attachment,
            amount=amount,
            speed=speed,
        )

    @image_effect.group(name="crop", invoke_without_command=True)
    async def image_effect_crop(self, ctx: Context) -> None:
        """Crop a User/Emoji/Media URL into a shape."""
        await ctx.send_help(ctx.command)

    @image_effect_crop.command(name="circle")
    async def image_effect_crop_circle(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Crop a User/Emoji/Media URL into a circle."""
        await self._apply_image_effect(
            ctx,
            "crop",
            source=media or "",
            attachment=attachment,
            shape="circle",
        )

    @image_effect_crop.command(name="triangle")
    async def image_effect_crop_triangle(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Crop a User/Emoji/Media URL into a triangle."""
        await self._apply_image_effect(
            ctx,
            "crop",
            source=media or "",
            attachment=attachment,
            shape="triangle",
        )

    @effect_3.group(name="mirror", invoke_without_command=True)
    async def image_effect_mirror(self, ctx: Context) -> None:
        """Mirror one side of a User/Emoji/Media URL onto the other."""
        await ctx.send_help(ctx.command)

    @image_effect_mirror.command(name="bottom")
    async def image_effect_mirror_bottom(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Mirror the bottom half of a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media or "",
            attachment=attachment,
            direction="bottom",
        )

    @image_effect_mirror.command(name="right")
    async def image_effect_mirror_right(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Mirror the right half of a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media or "",
            attachment=attachment,
            direction="right",
        )

    @image_effect_mirror.command(name="left")
    async def image_effect_mirror_left(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Mirror the left half of a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media or "",
            attachment=attachment,
            direction="left",
        )

    @image_effect_mirror.command(name="top")
    async def image_effect_mirror_top(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Mirror the top half of a User/Emoji/Media URL."""
        await self._apply_image_effect(
            ctx,
            "mirror",
            source=media or "",
            attachment=attachment,
            direction="top",
        )

    @effect_3.command(name="overlay")
    async def effect_3_overlay(
        self,
        ctx: Context,
        media: str | None = None,
        overlay_media: str | None = None,
        audio_media: str | None = None,
        flag: str | None = None,
        attachment: discord.Attachment | None = None,
        overlay_attachment: discord.Attachment | None = None,
        audio_attachment: discord.Attachment | None = None,
        opacity: float = 70.0,
        scale: float = 1.0,
        size: str | None = None,
        position: str = "center",
        x: int = 0,
        y: int = 0,
        start: float = 0.0,
        stop: float = 0.0,
        stretch: bool = False,
        extend: bool = False,
        overlay_audio: bool = True,
        at: float = 0.0,
        source_start: float = 0.0,
        source_stop: float = 0.0,
        duration: float = 0.0,
        volume: float = 1.0,
        pitch: float = 0.0,
        random_time: bool = False,
    ) -> None:
        """Overlay visual media or mix audio into another media item."""
        if audio_media or audio_attachment is not None:
            if flag or overlay_media or overlay_attachment is not None:
                raise commands.BadArgument(
                    "Choose visual overlay options or audio media, not both."
                )
            await self._apply_video_effect(
                ctx,
                "audiooverlay",
                source=media or "",
                attachment=attachment,
                second_source=audio_media or "",
                second_attachment=audio_attachment,
                at=at,
                source_start=source_start,
                source_stop=source_stop,
                duration=duration,
                volume=volume,
                pitch=pitch,
                random_time=random_time,
            )
            return
        if flag and (overlay_media or overlay_attachment is not None):
            raise commands.BadArgument(
                "Choose a flag or an overlay media item, not both."
            )
        options: dict[str, Any] = {
            "opacity": opacity,
            "scale": scale,
            "position": position,
            "x": x,
            "y": y,
            "start": start,
            "stop": stop,
            "stretch": stretch,
            "extend": extend,
            "overlay_audio": overlay_audio,
        }
        if size:
            options["size"] = size
        if flag:
            options["overlay_data"] = await self._flag_data(ctx, flag)
            options["_flag_name"] = flag
            options["stretch"] = True
        await self._apply_image_effect(
            ctx,
            "overlay",
            source=media or "",
            attachment=attachment,
            second_source=overlay_media or "",
            second_attachment=overlay_attachment,
            **options,
        )

    @image_effect.command(name="reverse")
    async def video_effects_reverse(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Reverse a User/Emoji/Media URL.

        -# -start     Start reversing at this time in seconds.
        -# -stop      Stop reversing at this time in seconds.
        -# -duration  Reverse for this many seconds.
        """
        await self._apply_video_effect(
            ctx,
            "reverse",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @app_commands.command(name="convert")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        output_format="The format to convert every file into",
        media=MEDIA_INPUT_DESCRIPTION,
        attachment_1="First media file",
        attachment_2="Second media file",
        attachment_3="Third media file",
        attachment_4="Fourth media file",
        attachment_5="Fifth media file",
    )
    async def video_effects_convert(
        self,
        interaction: discord.Interaction["Fishie"],
        output_format: Literal[
            "mp4",
            "mov",
            "webm",
            "gif",
            "mp3",
            "wav",
            "ogg",
            "opus",
        ],
        media: str | None = None,
        attachment_1: discord.Attachment | None = None,
        attachment_2: discord.Attachment | None = None,
        attachment_3: discord.Attachment | None = None,
        attachment_4: discord.Attachment | None = None,
        attachment_5: discord.Attachment | None = None,
    ) -> None:
        """Convert up to five media files to another format.

        Choose GIF for images, animations, videos, or audio waveforms;
        MP4, MOV, or WebM for video; or MP3, WAV, OGG, or Opus for audio.
        """
        ctx = cast("Context", await self.bot.get_context(interaction))
        attachments = [
            attachment
            for attachment in (
                attachment_1,
                attachment_2,
                attachment_3,
                attachment_4,
                attachment_5,
            )
            if attachment is not None
        ]
        await self._convert_effect(
            ctx,
            output_format,
            source=media or "",
            attachments=attachments,
        )

    @image_effect.group(name="bass", invoke_without_command=True)
    async def video_effects_bass(self, ctx: Context) -> None:
        """Change the bass of a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @video_effects_bass.command(name="boost")
    async def video_effects_bass_boost(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        gain: float = 12.0,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Boost the bass of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "bassboost",
            source=media or "",
            attachment=attachment,
            gain=gain,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_bass.command(name="lower")
    async def video_effects_bass_lower(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        gain: float = 12.0,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Lower the bass of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "basslower",
            source=media or "",
            attachment=attachment,
            gain=gain,
            start=start,
            stop=stop,
            duration=duration,
        )

    @image_effect.group(name="audio", invoke_without_command=True)
    async def video_effects_audio(self, ctx: Context) -> None:
        """Apply an audio effect to a User/Emoji/Media URL."""
        await ctx.send_help(ctx.command)

    @video_effects_audio.command(name="volume")
    async def video_effects_audio_volume(
        self,
        ctx: Context,
        volume: float,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Change the volume of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "volume",
            source=media or "",
            attachment=attachment,
            volume=volume,
            start=start,
            stop=stop,
            duration=duration,
        )

    @image_effect.command(name="adhd")
    async def image_effect_adhd(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Randomly speed up and slow down a video or audio file."""
        await self._apply_video_effect(
            ctx,
            "adhd",
            source=media or "",
            attachment=attachment,
        )

    @video_effects_audio.command(name="reverse")
    async def video_effects_audio_reverse(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Reverse the audio of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audioreverse",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="reverb")
    async def video_effects_audio_reverb(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        room: float = 0.5,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Add reverb to a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audioreverb",
            source=media or "",
            attachment=attachment,
            room=room,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="extract")
    async def video_effects_audio_extract(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
    ) -> None:
        """Extract audio tracks from a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "extract",
            source=media or "",
            attachment=attachment,
        )

    @video_effects_audio.command(name="replace")
    async def video_effects_audio_replace(
        self,
        ctx: Context,
        media: str | None = None,
        audio_url: str | None = None,
        attachment: discord.Attachment | None = None,
        audio_attachment: discord.Attachment | None = None,
    ) -> None:
        """Replace the audio of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audioreplace",
            source=media or "",
            attachment=attachment,
            second_source=audio_url or "",
            second_attachment=audio_attachment,
        )

    @video_effects_audio.command(name="overlay")
    async def video_effects_audio_overlay(
        self,
        ctx: Context,
        audio_media: str | None = None,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        audio_attachment: discord.Attachment | None = None,
        at: float = 0.0,
        source_start: float = 0.0,
        source_stop: float = 0.0,
        duration: float = 0.0,
        volume: float = 1.0,
        pitch: float = 0.0,
        random_time: bool = False,
    ) -> None:
        """Mix audio from another audio or video file into the main media."""
        await self._apply_video_effect(
            ctx,
            "audiooverlay",
            source=media or "",
            attachment=attachment,
            second_source=audio_media or "",
            second_attachment=audio_attachment,
            at=at,
            source_start=source_start,
            source_stop=source_stop,
            duration=duration,
            volume=volume,
            pitch=pitch,
            random_time=random_time,
        )

    @video_effects_audio.command(name="sound-effect")
    async def video_effects_audio_sound_effect(
        self,
        ctx: Context,
        effect: str = "random",
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        at: float = 0.0,
        source_start: float = 0.0,
        source_stop: float = 0.0,
        duration: float = 0.0,
        volume: float = 1.0,
        pitch: float = 0.0,
        speed: float = 1.0,
        random_time: bool = True,
        loop: bool = False,
        fade_in: float = 0.0,
        fade_out: float = 0.0,
        full_random: bool = False,
    ) -> None:
        """Mix a bundled sound effect into a User/Emoji/Media URL."""
        options = _prepare_sound_effect_options(
            {
                "random_time": random_time,
                "loop": loop,
                "fade_in": fade_in,
                "fade_out": fade_out,
                "pitch": pitch,
                "speed": speed,
                "fullrandom": full_random,
            }
        )
        try:
            selected = find_audio_effect(effect)
        except ValueError as error:
            raise commands.BadArgument(str(error)) from error
        sound_data = await asyncio.to_thread(selected.path.read_bytes)
        await self._apply_video_effect(
            ctx,
            "soundeffect",
            source=media or "",
            attachment=attachment,
            second_data=sound_data,
            note=f"Sound effect: {selected.label}",
            at=at,
            source_start=source_start,
            source_stop=source_stop,
            duration=duration,
            volume=volume,
            **options,
        )

    @video_effects_audio.command(name="destroy")
    async def video_effects_audio_destroy(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        amount: int = 6,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Destroy the audio quality of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiodestroy",
            source=media or "",
            attachment=attachment,
            amount=amount,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="compress")
    async def video_effects_audio_compress(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        ratio: float = 4.0,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Compress the audio of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiocompress",
            source=media or "",
            attachment=attachment,
            ratio=ratio,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="channels-combine")
    async def video_effects_audio_channels_combine(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Combine the audio channels of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "channelscombine",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="pitch")
    async def video_effects_audio_pitch(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        semitones: float = 3.0,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Change the pitch of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiopitch",
            source=media or "",
            attachment=attachment,
            semitones=semitones,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="underwater")
    async def video_effects_audio_underwater(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Apply an underwater effect to a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiounderwater",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="nightcore")
    async def video_effects_audio_nightcore(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Apply a nightcore effect to a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audionightcore",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="deepvoice")
    async def video_effects_audio_deepvoice(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Lower the voice of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiodeepvoice",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="surround")
    async def video_effects_audio_surround(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Widen the stereo field of a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audiosurround",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )

    @video_effects_audio.command(name="echo")
    async def video_effects_audio_echo(
        self,
        ctx: Context,
        media: str | None = None,
        attachment: discord.Attachment | None = None,
        start: float = 0.0,
        stop: float = 0.0,
        duration: float = 0.0,
    ) -> None:
        """Add an echo to a User/Emoji/Media URL."""
        await self._apply_video_effect(
            ctx,
            "audioecho",
            source=media or "",
            attachment=attachment,
            start=start,
            stop=stop,
            duration=duration,
        )
