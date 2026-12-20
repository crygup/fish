"""Discord delivery and temporary-hosting helpers for media effects."""

from __future__ import annotations

import mimetypes
import time
from io import BytesIO
from typing import TYPE_CHECKING

import discord
from discord import MediaGalleryItem, ui
from PIL import Image

from utils import TemporaryMediaError, upload_temporary_media
from utils.hosted_media import MediaItem, MediaPost, media_footer, upload_limit

from .processing import EffectResult, compress_media_to_size

if TYPE_CHECKING:
    from core.bot import Fishie
    from extensions.context import Context


def _safe_filename(filename: str) -> str:
    return filename.replace("/", "_").replace("\\", "_")


async def send_effect_result(
    bot: Fishie,
    ctx: Context,
    result: EffectResult,
    *,
    started: float,
    note: str = "",
    original_size: int | None = None,
) -> None:
    """Deliver one processed file, hosting only when Discord cannot accept it."""

    max_size = upload_limit(ctx)
    compressed = False
    if len(result.data) > max_size:
        original_result = result
        try:
            result = await compress_media_to_size(
                result.data,
                result.filename,
                max_size,
            )
        except ValueError:
            result = original_result
        compressed = result.data != original_result.data

    info_text = media_footer(
        ctx.author.mention, len(result.data), time.monotonic() - started,
        original_size=original_size,
    )
    if note:
        info_text += " · " + " ".join(note.splitlines())
    if compressed:
        info_text += " · Compressed to fit the server upload limit"

    filename = _safe_filename(result.filename)
    hosted_url: str | None = None
    if len(result.data) > max_size:
        try:
            hosted_url = await upload_temporary_media(
                bot,
                result.data,
                filename,
                content_type=mimetypes.guess_type(filename)[0],
            )
        except TemporaryMediaError as error:
            raise ValueError(
                "The result is too large for Discord and could not be hosted "
                "temporarily. Try fewer effects, a shorter video, or a smaller source."
            ) from error
    if hosted_url is not None:
        post = MediaPost(
            (MediaItem(filename, len(result.data), hosted_url, result.displayable),),
            max_size,
            footer=info_text,
        )
        await ctx.send(
            **post.render(bot.embedcolor),
            reference=ctx.message.to_reference(fail_if_not_exists=False),
        )
        return

    if not result.displayable:
        await ctx.send(
            content=info_text,
            file=discord.File(BytesIO(result.data), filename),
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
        reference=ctx.message.to_reference(fail_if_not_exists=False),
    )


async def send_effect_results(
    bot: Fishie,
    ctx: Context,
    results: list[EffectResult],
    *,
    started: float,
) -> None:
    """Deliver several converted files with one consistent CV2 footer."""

    if not results:
        raise ValueError("No files were converted.")
    max_size = upload_limit(ctx)
    fitted_results: list[EffectResult] = []
    for result in results:
        if len(result.data) > max_size:
            try:
                result = await compress_media_to_size(
                    result.data,
                    result.filename,
                    max_size,
                )
            except ValueError:
                pass
        fitted_results.append(result)
    results = fitted_results

    hosted_urls: dict[int, str] = {}
    for index, result in enumerate(results):
        if len(result.data) <= max_size:
            continue
        filename = _safe_filename(result.filename)
        try:
            hosted_urls[index] = await upload_temporary_media(
                bot,
                result.data,
                filename,
                content_type=mimetypes.guess_type(filename)[0],
            )
        except TemporaryMediaError as error:
            raise ValueError(
                "At least one converted file is too large for Discord and "
                "could not be hosted temporarily."
            ) from error

    items = tuple(
        MediaItem(
            _safe_filename(result.filename),
            len(result.data),
            hosted_urls.get(index),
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
        footer=media_footer(
            ctx.author.mention, sum(item.size for item in items), time.monotonic() - started
        ),
    )
    await ctx.send(
        files=files,
        **post.render(bot.embedcolor),
        reference=ctx.message.to_reference(fail_if_not_exists=False),
    )
