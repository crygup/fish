"""Native slash menus for the existing media commands.

Rows are (slash path, description, text command), or (path, description,
selector, *text commands) when the same options work across several effects.
The renderer, defaults, bounds and choice sets come from the text pipeline.
"""

from __future__ import annotations

import inspect
from typing import Any

import discord
from discord import app_commands as app
from discord.ext import commands

from . import commands as fx
from . import inspection
from .fonts import font_names

MENUS = {
    "media": (
        ("resize", "Resize or crop to fit", "resize"),
        ("crop shape", "Cut out a shape", "shape", "crop circle", "crop triangle"),
        ("crop ratio", "Crop without stretching", "crop ratio"),
        ("crop rectangle", "Crop a rectangle", "crop rectangle"),
        ("rotate", "Turn by degrees", "rotate"),
        ("flip", "Flip on one axis", "flip"),
        (
            "mirror",
            "Reflect one side",
            "side",
            "mirror bottom",
            "mirror left",
            "mirror right",
            "mirror top",
        ),
        ("combine", "Join two files", "combine"),
        ("overlay", "Layer one file on another", "overlay"),
        ("flag", "Overlay a flag", "overlay flag"),
        (
            "remove",
            "Trim bars, captions or outros",
            "part",
            "remove bars",
            "remove caption",
            "remove outro reels",
            "remove outro tiktok",
        ),
        ("compress", "Shrink to a file limit", "compress"),
        ("speed", "Change playback speed", "speed"),
        ("reverse", "Reverse playback", "reverse"),
        ("info", "Inspect file details", "mediainfo"),
        ("colors", "Find dominant colors", "average-colors"),
        ("gif frame", "Extract a still", "frame"),
        ("gif frames", "Export all frames", "frames"),
        ("gif loop", "Set loop count", "gifloop"),
        ("gif make", "Make a GIF", "togif"),
        ("gif freeze", "Freeze a GIF", "freeze"),
        ("gif unfreeze", "Unfreeze a GIF", "unfreeze"),
        ("stabilize", "Reduce camera shake", "stabilize"),
        ("caption", "Caption a file", "caption"),
        ("meme", "Make a meme", "meme"),
        ("text write", "Draw text", "text-effect"),
        ("text emojify", "Write using emojis", "emojify"),
        ("text ocr", "Read text", "ocr"),
        ("text translate", "Translate visible text", "ocrtranslate"),
        ("text transcribe", "Transcribe speech", "transcribe"),
        (
            "audio effect",
            "Apply an audio preset",
            "preset",
            "audio channels-combine",
            "audio deepvoice",
            "audio echo",
            "audio nightcore",
            "audio reverse",
            "audio surround",
            "audio underwater",
        ),
        ("audio compress", "Reduce dynamic range", "audio compress"),
        ("audio destroy", "Distort sound", "audio destroy"),
        ("audio extract", "Extract audio", "audio extract"),
        ("audio overlay", "Mix another track", "audio overlay"),
        ("audio pitch", "Shift pitch", "audio pitch"),
        ("audio replace", "Replace the soundtrack", "audio replace"),
        ("audio reverb", "Add reverb", "audio reverb"),
        ("audio sound", "Mix in a sound effect", "audio sound-effect"),
        ("audio sounds", "Browse sound effects", "sound-effects"),
        ("audio volume", "Change volume", "audio volume"),
        ("audio bass", "Boost or cut bass", "mode", "bass boost", "bass lower"),
        ("audio normalize", "Even out volume", "normalize"),
        (
            "color adjust",
            "Adjust the picture",
            "setting",
            "brightness",
            "contrast",
            "saturation",
        ),
        ("color tint", "Add a color wash", "tint"),
        ("color exposure", "Adjust exposure", "exposure"),
        ("color hue", "Rotate hue", "huerotate"),
        ("color sharpen", "Sharpen edges", "sharpen"),
    ),
    "effects": (
        ("shake", "Shake in a loop", "shake"),
        ("blur", "Blur all or part", "blur"),
        ("spin", "Spin in a circle", "spin"),
        ("zoom", "Zoom in", "zoom"),
        ("dvd", "Bounce a DVD logo", "dvd"),
        ("typewriter", "Animate typing", "typewriter"),
        ("random", "Choose a random effect", "random"),
        (
            "look",
            "VHS, CRT, trails and more",
            "style",
            "crt",
            "datamosh",
            "ghost",
            "trails",
            "vhs",
        ),
        (
            "filter",
            "Apply a color filter",
            "style",
            "falsecolor",
            "oilpaint",
            "watercolor",
        ),
        ("deepfry", "Deep fry media", "deepfry"),
        ("pixelate", "Make blocky pixels", "pixelate"),
        ("glitch", "Glitch the picture", "glitch"),
        ("boomerang", "Loop back and forth", "boomerang"),
        ("fade", "Fade in or out", "direction", "fade in", "fade out"),
        ("slide", "Slide in or out", "mode", "slidein", "slideout"),
        (
            "motion loop",
            "Wave, jump, ripple or swing",
            "style",
            "jump",
            "pendulum",
            "ripple",
            "wave",
        ),
        ("motion bounce", "Bounce up and down", "bounce"),
        ("motion wiggle", "Wiggle back and forth", "wiggle"),
        ("motion morph", "Morph two images", "morph"),
        ("motion slideshow", "Cycle through photos", "slideshow"),
        ("motion rainbow", "Cycle colors", "rainbow"),
        ("motion disintegrate", "Break into pieces", "disintegrate"),
        ("motion hallway", "Make a hallway", "hallway"),
        ("motion parallax", "Add parallax", "parallax"),
        ("motion lag", "Simulate lag", "lag"),
        ("motion adhd", "Vary playback speed", "adhd"),
        ("motion tremble", "Tremble the frame", "tremble"),
        ("motion shuffle", "Shuffle frames", "shuffle"),
        ("motion spin3d", "Spin in 3D", "spin3d"),
        ("motion globe", "Wrap on a globe", "globe"),
        ("motion solid", "Spin a 3D shape", "shape", "cube", "pyramid"),
        ("tone", "Invert or grayscale", "mode", "grayscale", "invert"),
        ("texture", "Add noise or grain", "style", "grain", "noise"),
        ("finish", "Sepia or vignette", "style", "sepia", "vignette"),
        ("jpeg", "Add JPEG artifacts", "jpeg"),
        ("warp distort", "Warp the image", "distort"),
        ("warp bricks", "Turn into bricks", "legoify"),
        ("warp quilt", "Repeat in tiles", "quilt"),
        ("warp enlarge", "Enlarge the image", "enlarge"),
        ("warp burst", "Explode or implode", "mode", "explode", "implode"),
        ("warp fisheye", "Bend like a lens", "fisheye"),
        ("warp magik", "Liquid distortion", "magik"),
        ("warp swirl", "Twist the image", "swirl"),
        ("warp animated-magik", "Animate distortion", "amagik"),
        ("warp animated-swirl", "Animate a twist", "aswirl"),
        ("warp squish", "Squash and stretch", "squishy"),
    ),
}

GROUP_DESCRIPTIONS = {
    "media": "Edit, inspect or convert media.",
    "effects": "Apply visual effects and animations.",
    "crop": "Crop by shape, ratio or region.",
    "gif": "Make GIFs or edit their frames.",
    "text": "Write, read or translate text.",
    "audio": "Edit sound and audio tracks.",
    "color": "Adjust color or lighting.",
    "motion": "Animate an image or clip.",
    "warp": "Distort shapes and patterns.",
}

# Public names where the engine uses a different spelling.
_NAMES = {
    "blur_type": "type",
    "preserve_transparency": "preserve",
    "fullrandom": "full-random",
    "firstbg": "first-background",
    "nooutline": "no-outline",
    "outlinewidth": "outline-width",
    "fontsize": "font-size",
    "no_audio": "mute",
    "effect": "sound",
    "source_start": "start",
    "source_stop": "stop",
    "lang": "from",
    "scale_bottom": "bottom-scale",
    "scale_top": "scale",
}

_BOUNDS = {
    ("averagecolors", "count"): (1, 12),
    ("gifloop", "plays"): (0, 65536),
    ("typewriter", "fontsize"): (8, 96),
    ("typewriter", "outlinewidth"): (0, 12),
    ("dvd", "radius"): (1, None),
    ("meme", "scale_top"): (0.1, 10.0),
    ("meme", "scale_bottom"): (0.1, 10.0),
}

_FIELDS = {
    "datamosh": {},  # The shared look menu only accepts a source and preset.
    "mediainfo": {},
    "transcribe": {"srt": bool},
    "sound-effects": {},
    "ocr": {"lang": str},
    "ocrtranslate": {"lang": str, "to": str},
    "emojify": {"text": str, "background": str, "foreground": str},
    "cropratio": {"ratio": str},
    "croprectangle": {"x": int, "y": int, "width": int, "height": int},
    "meme": {"text": str, "scale_top": float, "scale_bottom": float},
    "random": {"fullrandom": bool},
    "averagecolors": {"count": int, "fullrandom": bool},
}

_LABELS = {
    "media": "User, emoji or URL",
    "start": "Start in seconds",
    "stop": "End in seconds",
    "duration": "Length in seconds",
    "scale": "Size multiplier",
    "ratio": "Aspect ratio, e.g. 16:9",
    "size": "Dimensions, e.g. 720x480",
    "shape": "Choose a shape",
    "x": "Horizontal offset",
    "y": "Vertical offset",
    "width": "Pixel width",
    "height": "Pixel height",
    "degrees": "Angle in degrees",
    "axis": "Axis to use",
    "side": "Side to keep",
    "second": "Second source URL or user",
    "position": "Placement",
    "mode": "Mode to use",
    "audio": "Audio to keep",
    "opacity": "Opacity percent",
    "stretch": "Stretch to fit",
    "extend": "Expand canvas",
    "mute": "Mute overlay",
    "flag": "Flag name",
    "part": "What to remove",
    "speed": "Speed multiplier",
    "count": "Number of colors",
    "at": "Time or frame",
    "plays": "Loops, 0 forever",
    "text": "Text to show",
    "bottom-scale": "Bottom text scale",
    "font": "Font name",
    "color": "Name or hex code",
    "style": "Style to use",
    "bold": "Bold text",
    "background": "Background color",
    "padding": "Padding in pixels",
    "foreground": "Foreground emoji",
    "language": "Text language",
    "from": "Source language",
    "to": "Target language",
    "srt": "Return subtitles",
    "preset": "Audio effect",
    "amount": "Effect strength",
    "volume": "Volume multiplier",
    "pitch": "Pitch shift",
    "semitones": "Pitch shift, -12 to 12",
    "room": "Room size",
    "sound": "Sound name or ID",
    "loop": "Repeat sound",
    "fade-in": "Fade-in seconds",
    "fade-out": "Fade-out seconds",
    "full-random": "Randomize all",
    "gain": "Gain in dB",
    "radius": "Radius in pixels",
    "type": "Blur style",
    "clockwise": "Spin clockwise",
    "forever": "Loop the zoom",
    "corners": "Corner behavior",
    "spin": "Spin the sprite",
    "transparent": "No background",
    "font-size": "Text height",
    "outline": "Outline color",
    "outline-width": "Outline thickness",
    "no-outline": "Disable outline",
    "setting": "What to adjust",
    "intensity": "Effect strength",
    "preserve": "Keep transparency",
    "direction": "Direction",
    "method": "Lag behavior",
    "multi": "Use multiple styles",
    "tilt": "Tilt angle",
    "zoom": "Magnification",
    "rotation": "Initial angle",
    "stops": "Exposure stops",
    "quality": "JPEG quality",
    "tiles": "Tiles per side",
    "strength": "Effect strength",
    "stroke-color": "Stroke color",
    "stroke-width": "Outline width",
    "shadow-color": "Text shadow color",
    "align": "Text alignment",
    "attachment": "Upload media",
    "file2": "Second file",
    "first-background": "Use first as backdrop",
    "random-time": "Randomize placement",
    "background-opacity": "Opacity, 0 to 255",
}

_DETAILS = {
    ("shake", "amount"): "Shake strength (default 10)",
    ("shake", "speed"): "Speed multiplier (default 1)",
    ("resize", "scale"): "Multiply both dimensions",
    ("compress", "target"): "Limit, e.g. 8MB (default: server limit)",
    ("legoify", "size"): "Brick size in pixels",
    ("pixelate", "size"): "Block size in pixels",
    ("audiocompress", "ratio"): "Compression ratio",
    ("dvd", "corners"): "Which corners to hit",
    ("emojify", "background"): "Background emoji",
    ("blur", "position"): "Center x,y",
    ("text", "opacity"): "Opacity, 0 to 1",
    ("text", "size"): "Font size",
    ("audiooverlay", "at"): "Insert at (seconds)",
    ("soundeffect", "at"): "Insert at (seconds)",
    ("soundeffect", "fullrandom"): "Randomize pitch and speed",
    ("averagecolors", "fullrandom"): "Random color count",
    ("ocrtranslate", "to"): "Target (default English)",
    ("ocrtranslate", "from"): "Source (default auto)",
    ("typewriter", "size"): "Canvas size, e.g. 480x270",
}


def _target(command: str) -> tuple[str, dict[str, Any]]:
    key = tuple(command.split())
    if len(key) == 3 and key in fx.PIPELINE_TRIPLE_EFFECTS:
        return fx.PIPELINE_TRIPLE_EFFECTS[key]
    if len(key) == 2 and key in fx.PIPELINE_QUALIFIED_EFFECTS:
        return fx.PIPELINE_QUALIFIED_EFFECTS[key]
    if command == "text-effect":
        return "text", {}
    if command == "audio volume":
        return "volume", {}
    return fx.PIPELINE_EFFECT_ALIASES.get(command, command), {}


def _fields(effect: str, preset: dict[str, Any]) -> dict[str, Any]:
    fields: dict[str, Any]
    if effect in _FIELDS:
        fields = _FIELDS[effect].copy()
    else:
        _, values, switches = fx.PIPELINE_EFFECTS[effect]
        fields = {
            k: (bool if t is fx._parse_bool else t) for k, (_, t, _) in values.items()
        }
        fields.update(dict.fromkeys(switches, bool))
    for key in (
        *preset,
        "norandom",
        "top",
        "bottom",
        "left",
        "right",
        "allcorners",
        "sprite",
    ):
        fields.pop(key, None)
    if effect in {"dvd", "typewriter", "overlay"}:
        fields["fullrandom"] = bool
    if effect == "dvd":
        fields["corners"] = str
    if effect in {
        "overlay",
        "audiooverlay",
        "audioreplace",
        "combine",
        "morph",
        "slideshow",
        "dvd",
    }:
        fields.pop("overlay", None)
        if effect in {"audiooverlay", "audioreplace"}:
            fields.pop("audio")
        fields["second"] = str
        fields["file2"] = discord.Attachment
        if effect in {"slideshow", "dvd"}:
            for index in range(3, 11):
                fields[f"file{index}"] = discord.Attachment
    if (
        effect in fx.VIDEO_TIMED_VISUAL_EFFECTS - {"removebars", "removecaption"}
        or effect == "overlayflag"
    ):
        fields.update(start=float, stop=float)
    if effect not in {"emojify", "sound-effects"}:
        fields = {"media": str, "attachment": discord.Attachment, **fields}
    return fields


def _annotation(effect: str, key: str, kind: Any) -> Any:
    bounds = fx.EFFECT_NUMERIC_BOUNDS.get(effect, {}).get(key)
    limits = _BOUNDS.get((effect, key))
    if bounds:
        limits = bounds[:2]
    elif effect in fx.editing.GENERATORS:
        if key == "speed":
            limits = (0.25, 4)
        elif key == "amount":
            limits = (1, 50)
    elif effect == "croprectangle" and key in {"x", "y", "width", "height"}:
        limits = (0 if key in {"x", "y"} else 1, None)
    if limits and kind in (float, int):
        low, high = limits
        return app.Range[kind, kind(low), kind(high) if high is not None else None]
    if key == "text" and effect in {"typewriter", "emojify"}:
        return app.Range[str, 1, 120 if effect == "typewriter" else 80]
    return kind


def _suggestions(effect: str, key: str) -> tuple[str, ...]:
    if key == "flag":
        return (
            *fx.PRIDE_FLAGS,
            "pirate",
            *(getattr(c, "name") for c in fx.pycountry.countries),
        )
    if key == "font":
        return font_names()
    if key == "lang":
        return ("auto", *(inspection.LANGUAGES.get(k, k) for k in inspection.OCR))
    if key == "to":
        return tuple(inspection.LANGUAGES.values())
    if key == "ratio":
        return ("16:9", "9:16", "1:1", "4:3", "3:2", "21:9", "4:5")
    if key == "size":
        if effect == "compress":
            return ("auto", "5MB", "8MB", "10MB", "25MB", "50MB", "100MB")
        if effect in {"dvd", "typewriter"}:
            return ("480x270", "320x320", "640x360", "360x640")
        return ("1280x720", "1920x1080", "1080x1920", "512x512", "128x128")
    if effect == "emojify" and key in {"foreground", "background"}:
        return ("😂", "🅱️", "🔥", "💀", "⬛", "⬜", "🟦", "🟥")
    if key in {"color", "background", "outline", "stroke_color", "shadow_color"}:
        return (
            "white",
            "black",
            "red",
            "orange",
            "yellow",
            "green",
            "blue",
            "purple",
            "pink",
            "#5865f2",
        )
    if key == "position" and effect != "blur":
        return (
            "center",
            "top",
            "bottom",
            "left",
            "right",
            "top-left",
            "top-right",
            "bottom-left",
            "bottom-right",
        )
    if key == "at" and effect == "frame":
        return ("0", "0:01", "#3")
    return ()


async def _media_choices(
    interaction: discord.Interaction, current: str
) -> list[app.Choice[str]]:
    """Suggest avatars and emoji from this server only. URLs remain free-form."""
    query = current.strip().casefold()
    if not query:
        return [app.Choice(name="My avatar", value=interaction.user.mention)]
    guild = interaction.guild
    if not guild or query.startswith(("http", "<")):
        return []
    results: list[app.Choice[str]] = []
    if not query.startswith("@"):
        for emoji in guild.emojis:
            if query.strip(":") in emoji.name.casefold():
                results.append(app.Choice(name=f":{emoji.name}:", value=str(emoji)))
                if len(results) >= 25:
                    return results
    if not query.startswith(":"):
        for member in guild.members:
            if query.lstrip("@") in f"{member.name} {member.display_name}".casefold():
                label = f"{member.display_name} (@{member.name})"
                results.append(app.Choice(name=label[:100], value=member.mention))
                if len(results) >= 25:
                    break
    return results


def _complete(effect: str, key: str):
    if key in {"media", "second"}:
        return _media_choices
    if key == "effect":
        values = [
            ("Random", "random"),
            *((s.label, str(s.id)) for s in fx.audio_effect_catalog()),
        ]
    else:
        values = [(v, v) for v in _suggestions(effect, key)]
    if not values:
        return None

    async def suggest(
        interaction: discord.Interaction, current: str
    ) -> list[app.Choice[str]]:
        query = current.strip().casefold()
        return [
            app.Choice(name=label[:100], value=value)
            for label, value in values
            if query in label.casefold() or query in value.casefold()
        ][:25]

    return suggest


def _variant(name: str) -> str:
    if name.startswith("remove "):
        return name.removeprefix("remove ").replace(" ", "-")
    if name in {"slidein", "slideout"}:
        return name[5:]
    return name.split()[-1]


def _choices(effect: str, key: str) -> tuple[str, ...]:
    if key in {"flag", "effect"}:
        return ()  # Search larger catalogs using autocomplete.
    if effect == "text":
        if key == "style":
            return ("normal", "outline", "shadow", "box")
        if key == "align":
            return ("left", "center", "right")
    if key == "corners":
        return ("random", "one", "all")
    return fx.EFFECT_CATEGORICAL_CHOICES.get(effect, {}).get(key, ())


def _make_command(
    cog: fx.Images, path: str, description: str, action: str, *names: str
) -> app.Command:
    selector = action if names else None
    variants = {_variant(n): n for n in names}
    first = next(iter(variants.values()), action)
    effect, preset = _target(first)
    fields = _fields(effect, preset)
    if selector:
        for name in variants.values():
            if fields != _fields(*_target(name)):
                raise ValueError(f"{path}: {name} has incompatible arguments")
        fields = {selector: str, **fields}

    async def invoke(interaction: discord.Interaction[Any], **values: Any) -> None:
        text_name = variants[values.pop(selector)] if selector else first
        ctx = await cog.bot.get_context(interaction)
        target = cog.bot.get_command(text_name)
        if target is None:
            raise RuntimeError(f"Unknown media command: {text_name}")
        ctx.command = target
        try:
            if not await cog.bot.can_run(
                ctx, call_once=True
            ) or not await target.can_run(ctx):
                raise commands.CheckFailure("That command is disabled.")
            await ctx.defer()
            limit = target._max_concurrency
            if limit:
                await limit.acquire(ctx.message)
            try:
                await _dispatch(
                    cog,
                    ctx,
                    text_name,
                    {k: v for k, v in values.items() if v is not None},
                )
            finally:
                if limit:
                    await limit.release(ctx.message)
        except commands.CommandError as error:
            await target.dispatch_error(ctx, error)
        except ValueError as error:
            await target.dispatch_error(ctx, commands.BadArgument(str(error)))

    # discord.py reads this signature once at registration and handles the
    # actual conversions and validation before calling invoke.
    param = inspect.Parameter
    params = [param("interaction", param.POSITIONAL_OR_KEYWORD)]
    descriptions, renames, choices, autocomplete = {}, {}, {}, {}
    for key, kind in fields.items():
        required = (
            key == selector
            or key == "text"
            or effect == "cropratio"
            and key == "ratio"
            or effect == "croprectangle"
            and key in {"x", "y", "width", "height"}
        )
        params.append(
            param(
                key,
                param.KEYWORD_ONLY,
                annotation=_annotation(effect, key, kind),
                default=param.empty if required else None,
            )
        )
        public = _NAMES.get(key, key.replace("_", "-"))
        if effect == "ocr" and key == "lang":
            public = "language"
        elif effect == "compress" and key == "size":
            public = "target"
        if public != key:
            renames[key] = public
        label = _DETAILS.get((effect, public)) or _LABELS.get(public)
        if not label and key.startswith("file"):
            label = f"Image {key[4:]}"
        if not label:
            raise ValueError(f"{path} lacks a description for {key}")
        descriptions[key] = label
        options = tuple(variants) if key == selector else _choices(effect, key)
        if options:
            choices[key] = [app.Choice(name=value, value=value) for value in options]
        elif kind is str and (suggest := _complete(effect, key)):
            autocomplete[key] = suggest

    setattr(invoke, "__signature__", inspect.Signature(params))
    app.describe(**descriptions)(invoke)
    app.rename(**renames)(invoke)
    app.choices(**choices)(invoke)
    app.autocomplete(**autocomplete)(invoke)
    routes = {name: f" {selector}:{key}" for key, name in variants.items()} or {
        first: ""
    }
    return app.Command(
        name=path.split()[-1],
        description=description,
        callback=invoke,
        extras={"media_commands": routes, "help_category": "Media Effects"},
    )


def build_groups(cog: fx.Images, menus: dict, descriptions: dict) -> list[app.Group]:
    groups = []
    for name, routes in menus.items():
        if not routes:
            raise ValueError(f"{name}: empty media group")
        root = app.Group(
            name=name,
            description=descriptions[name],
            allowed_contexts=app.AppCommandContext(
                guild=True, dm_channel=True, private_channel=True
            ),
            allowed_installs=app.AppInstallationType(guild=True, user=True),
        )
        children: dict[str, app.Group] = {}
        for path, description, *commands_ in routes:
            parent = root
            if " " in path:
                key = path.split()[0]
                if key not in children:
                    children[key] = app.Group(
                        name=key, description=descriptions[key], parent=root
                    )
                parent = children[key]
            parent.add_command(_make_command(cog, path, description, *commands_))
        groups.append(root)
    return groups


def slash_paths(roots: list[Any]) -> dict[str, dict[str, str]]:
    paths = {}
    for root in roots:
        for command in root.walk_commands() if isinstance(root, app.Group) else [root]:
            routes = command.extras.get("media_commands", {})
            if command.name in {"run", "convert"} and command.parent is None:
                routes = {command.name: ""}
            for name, suffix in routes.items():
                paths[name] = {
                    "slash_path": command.qualified_name,
                    "slash_usage": f"/{command.qualified_name}{suffix}",
                }
    for alias, name in (
        ("removebars", "remove bars"),
        ("removecaption", "remove caption"),
        ("audio adhd", "adhd"),
    ):
        paths[alias] = paths[name]
    return paths


async def _dispatch(
    cog: fx.Images, ctx: Any, name: str, values: dict[str, Any]
) -> None:
    effect, fixed = _target(name)
    source = values.pop("media", "").strip()
    attachment = values.pop("attachment", None)
    if source and attachment:
        raise commands.BadArgument(
            "Use either media or an attachment for the first input."
        )
    second = values.pop("second", "").strip()
    file2 = values.pop("file2", None)
    more = [values.pop(f"file{i}") for i in range(3, 11) if f"file{i}" in values]
    if second and file2:
        raise commands.BadArgument("Use either second or file2 for the second input.")
    if (second or file2 or more) and not (source or attachment):
        raise commands.BadArgument("Provide the first input using media or attachment.")
    # Context.from_interaction builds a synthetic message in argument order.
    # Normalize it explicitly: file2 must never become the primary attachment.
    ctx.message.attachments = [f for f in (attachment, file2, *more) if f is not None]

    if effect == "sound-effects":
        return await cog.sound_effects_catalog(ctx)
    if effect == "emojify":
        tiles = [values.get("background", "😂"), values.get("foreground", "🅱️")]
        if not all(
            fx.TwemojiConverter.is_unicode_emoji(tile)
            or discord.PartialEmoji.from_str(tile).id
            for tile in tiles
        ):
            raise commands.BadArgument("Use one emoji for each tile.")
        return await cog.emojify_command(ctx, text=" ".join([*tiles, values["text"]]))
    if effect in {"mediainfo", "ocr", "ocrtranslate", "transcribe"}:
        if "lang" in values:
            values["lang"] = inspection.language(values["lang"])
        if effect == "ocrtranslate":
            values["dest"] = inspection.language(values.pop("to", "en"), target=True)
        return await cog._inspect(ctx, effect, source, **values)
    if effect == "averagecolors":
        if values.pop("fullrandom", False) and "count" not in values:
            values["count"] = fx.random_module.randint(2, 12)
        return await cog._average_colors_effect(ctx, source=source, **values)
    if effect == "caption":
        return await cog._caption_effect(
            ctx, text=values["text"], media=source, attachment=attachment
        )
    if effect == "togif":
        return await cog._convert_effect(
            ctx, "gif", source=source, attachments=[attachment] if attachment else []
        )
    if effect == "random":
        if values.pop("fullrandom", False):
            timing = "".join(f" -{k} {v}" for k, v in values.items())
            return await cog._run_effect_pipeline(
                ctx,
                "random visual -fullrandom" + timing,
                source=source,
                attachment=attachment,
            )
        chosen = fx._random_effect_choices(1)[0]
        return await cog._apply_image_effect(
            ctx, chosen, source=source, note=f"Applied: random ({chosen})", **values
        )
    if effect == "cropratio":
        values["region"] = values.pop("ratio")
    elif effect == "croprectangle":
        values["region"] = ",".join(
            str(values.pop(k)) for k in ("x", "y", "width", "height")
        )
    elif effect == "dvd":
        corners = values.pop("corners", "random")
        if corners != "random":
            values["allcorners" if corners == "all" else "corners"] = True
    elif effect in {"fadein", "fadeout"}:
        values.setdefault("duration", 1.0)
    elif effect == "meme":
        text = values["text"].strip()
        if len(text) > 1 and text[0] == text[-1] and text[0] in {"'", '"'}:
            values["text"] = text[1:-1]
            values["meme_no_split"] = "|" not in text
        if not values["text"].strip():
            raise commands.BadArgument("Meme requires text.")

    engine, specs, switches = fx.PIPELINE_EFFECTS[effect]
    options: dict[str, Any] = {key: default for key, (_, _, default) in specs.items()}
    options.update(dict.fromkeys(switches, False))
    options.update(fixed)
    options.update(values)

    if effect in fx.EXTRA_EFFECTS:
        if values.get("fullrandom"):
            options = values.copy()
        if effect in {"dvd", "slideshow", "morph"}:
            options["_skip"] = 1 if attachment else 0
            options["second"] = second
        return await cog._apply_extra(ctx, effect, source, options)
    if effect == "text":
        return await cog._apply_text_effect(ctx, source=source, **options)
    if effect == "soundeffect":
        selector = options.pop("effect")
        return await cog._mix_sound(ctx, source, selector, options)
    if effect in {"speed", "globe", "spin3d"}:
        handler = {
            "speed": cog.image_effect_speed,
            "globe": cog.image_effect_globe,
            "spin3d": cog.image_effect_spin3d,
        }[effect]
        return await handler(ctx, media=source, attachment=attachment, **options)
    if effect in {"combine", "audiooverlay", "audioreplace"} and not (second or file2):
        raise commands.BadArgument("Provide another input using second or file2.")
    if effect == "combine":
        options.pop("second")
        return await cog._apply_combine_effect(
            ctx, source=source, second_source=second, second_attachment=file2, **options
        )
    if effect in {"audiooverlay", "audioreplace"}:
        options.pop("audio")
        engine = "video"
    if effect == "overlay":
        options.pop("overlay")
        options["overlay_audio"] = not options.pop("no_audio")
    if effect == "overlayflag":
        flag = options.pop("flag")
        options.update(
            overlay_data=await cog._flag_data(ctx, flag), _flag_name=flag, stretch=True
        )
        effect = "overlay"
    handler = cog._apply_video_effect if engine == "video" else cog._apply_image_effect
    await handler(
        ctx,
        effect,
        source=source,
        second_source=second,
        second_attachment=file2,
        **options,
    )
