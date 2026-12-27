"""Discord delivery and temporary-hosting helpers for media effects."""

from __future__ import annotations

import mimetypes
from io import BytesIO
from typing import TYPE_CHECKING

import discord
from discord import MediaGalleryItem, ui
from PIL import Image

from utils import TemporaryMedia, TemporaryMediaError, upload_temporary_media
from utils.hosted_media import MediaItem, MediaPost, media_footer, upload_limit

from .processing import EffectResult, compress_media_to_size

if TYPE_CHECKING:
    from core.bot import Fishie
    from extensions.context import Context


def _safe_filename(filename: str) -> str:
    return filename.replace("/", "_").replace("\\", "_")


async def _fit_result(result: EffectResult, max_size: int) -> EffectResult:
    if not result.displayable or len(result.data) <= max_size:
        return result
    try:
        return await compress_media_to_size(result.data, result.filename, max_size)
    except ValueError:
        return result


async def send_effect_result(
    bot: Fishie,
    ctx: Context,
    result: EffectResult,
    *,
    note: str = "",
    original_size: int | None = None,
) -> None:
    """Deliver one processed file, hosting only when Discord cannot accept it."""

    max_size = upload_limit(ctx)
    original_data = result.data
    result = await _fit_result(result, max_size)
    compressed = result.data != original_data

    info_text = media_footer(ctx, len(result.data), original_size=original_size)
    if note:
        info_text += " · " + " ".join(note.splitlines())
    if compressed:
        info_text += " · Compressed for Discord"

    filename = _safe_filename(result.filename)
    if len(result.data) > max_size:
        try:
            hosted = await upload_temporary_media(
                bot,
                result.data,
                filename,
                requester_id=ctx.author.id,
                content_type=mimetypes.guess_type(filename)[0],
            )
        except TemporaryMediaError as error:
            raise ValueError(
                "The result is too large to upload. Try a smaller file or fewer effects."
            ) from error
        post = MediaPost(
            (MediaItem(filename, len(result.data), hosted, result.displayable),),
            max_size,
            footer=info_text,
        )
        await ctx.send(
            **post.render(bot.embedcolor),
            allowed_mentions=discord.AllowedMentions.none(),
            reference=ctx.message.to_reference(fail_if_not_exists=False),
        )
        return

    if not result.displayable:
        await ctx.send(
            content=info_text,
            file=discord.File(BytesIO(result.data), filename),
            allowed_mentions=discord.AllowedMentions.none(),
            reference=ctx.message.to_reference(fail_if_not_exists=False),
        )
        return

    container = ui.Container(accent_color=bot.embedcolor)
    if filename in {"emoji.png", "emoji.gif"}:
        with Image.open(BytesIO(result.data)) as emoji:
            container.add_item(
                ui.TextDisplay(
                    f"**Discord emoji** · {emoji.width}×{emoji.height} · {emoji.format}"
                )
            )
    container.add_item(
        ui.MediaGallery(MediaGalleryItem(f"attachment://{filename}")),
    )
    container.add_item(ui.TextDisplay(info_text))
    view = ui.LayoutView(timeout=None)
    view.add_item(container)
    await ctx.send(
        file=discord.File(BytesIO(result.data), filename),
        view=view,
        allowed_mentions=discord.AllowedMentions.none(),
        reference=ctx.message.to_reference(fail_if_not_exists=False),
    )


async def send_effect_results(
    bot: Fishie,
    ctx: Context,
    results: list[EffectResult],
) -> None:
    """Deliver several converted files with one consistent CV2 footer."""

    if not results:
        raise ValueError("No files were converted.")
    max_size = upload_limit(ctx)
    results = [await _fit_result(result, max_size) for result in results]

    hosted: dict[int, TemporaryMedia] = {}
    for index, result in enumerate(results):
        if len(result.data) <= max_size:
            continue
        filename = _safe_filename(result.filename)
        try:
            hosted[index] = await upload_temporary_media(
                bot,
                result.data,
                filename,
                requester_id=ctx.author.id,
                content_type=mimetypes.guess_type(filename)[0],
            )
        except TemporaryMediaError as error:
            raise ValueError(
                "A converted file is too large to upload."
            ) from error

    items = tuple(
        MediaItem(
            _safe_filename(result.filename),
            len(result.data),
            hosted.get(index),
            result.displayable,
        )
        for index, result in enumerate(results)
    )
    files = [
        discord.File(BytesIO(result.data), item.filename)
        for result, item in zip(results, items)
        if not item.url
    ]
    post = MediaPost(
        items,
        max_size,
        footer=media_footer(ctx, sum(item.size for item in items)),
    )
    await ctx.send(
        files=files,
        **post.render(bot.embedcolor),
        allowed_mentions=discord.AllowedMentions.none(),
        reference=ctx.message.to_reference(fail_if_not_exists=False),
    )
