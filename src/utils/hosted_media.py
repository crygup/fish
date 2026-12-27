"""Temporary media presentations, with in-place Discord attachment promotion."""

from __future__ import annotations

import asyncio
import tempfile
import time
from contextlib import ExitStack, suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

import discord
from discord import ui

from .emojis import loading
from .media_edits import format_file_size, size_bytes
from .paths import DOWNLOADS_ROOT
from .temp_media import TemporaryMedia, TemporaryMediaError, read_temporary_media

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


def upload_limit(ctx: Context) -> int:
    if ctx.interaction is not None:
        return ctx.interaction.filesize_limit
    if ctx.guild is not None:
        return ctx.guild.filesize_limit
    return discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES


def compression_limit(ctx: Context, target: str) -> int:
    if target.strip().casefold() == "auto":
        return ctx.guild.filesize_limit if ctx.guild is not None else upload_limit(ctx)
    return size_bytes(target)


def media_footer(ctx: Context, size: int, *, original_size: int | None = None) -> str:
    invoker = ctx.interaction.user if ctx.interaction is not None else ctx.author
    sizes = format_file_size(size, compact=True)
    if original_size is not None:
        sizes = f"{format_file_size(original_size, compact=True)} → {sizes}"
    duration = f"{time.monotonic() - ctx.invoked_at:.1f}"
    unit = "second" if duration == "1.0" else "seconds"
    return f"-# Invoked by {invoker.mention}, {sizes}, took {duration} {unit}"


@dataclass(frozen=True)
class MediaItem:
    filename: str
    size: int
    hosted: TemporaryMedia | None
    gallery: bool

    @property
    def url(self) -> str | None:
        return self.hosted.url if self.hosted else None


@dataclass(frozen=True)
class MediaPost:
    """Keep only the file metadata while waiting for a button click."""

    items: tuple[MediaItem, ...]
    limit: int
    footer: str = ""
    plain: bool = False
    notice: str = "Links expire in {duration}"

    def oversized(self, item: MediaItem) -> bool:
        return item.url is not None and item.size > self.limit

    def render(self, color: discord.Colour | int) -> dict[str, Any]:
        # A retry or partial Nitro save must not restart any hosted file's clock.
        first = min(
            (i.hosted for i in self.items if i.hosted is not None),
            key=lambda file: file.expires,
            default=None,
        )
        remaining = max(0, first.expires - time.monotonic()) if first else 0
        button = (
            SaveUsingNitro(self, first.expires)
            if first and remaining and any(map(self.oversized, self.items))
            else None
        )
        if self.plain:
            # MKV files must never be embedded.
            view = ui.View(timeout=remaining).add_item(button) if button else None
            lines = [i.url for i in self.items if i.url]
            if self.footer:
                lines.append(self.footer)
            return {
                "content": "\n".join(lines) or None,
                "view": view,
            }

        container = ui.Container(accent_color=color)
        gallery = [
            discord.MediaGalleryItem(i.url or f"attachment://{i.filename}")
            for i in self.items
            if i.gallery
        ]
        if gallery:
            container.add_item(ui.MediaGallery(*gallery))
        for item in self.items:
            if not item.gallery:
                if item.url:
                    container.add_item(
                        ui.TextDisplay(f"[Open {item.filename}]({item.url})")
                    )
                else:
                    container.add_item(ui.File(f"attachment://{item.filename}"))
        text = self.footer
        if first:
            notice = self.notice.format(duration=first.duration)
            text = f"{text} · {notice}" if text else f"-# {notice}"
        if text:
            container.add_item(ui.TextDisplay(text))
        if button:
            container.add_item(ui.ActionRow(button))
        return {
            "view": ui.LayoutView(timeout=remaining if button else None).add_item(
                container
            )
        }


class SaveUsingNitro(ui.Button):
    def __init__(self, post: MediaPost, expires: float):
        super().__init__(label="Save using Nitro", style=discord.ButtonStyle.secondary)
        self.post = post
        self.expires = expires

    async def callback(self, interaction: discord.Interaction[Fishie]) -> None:
        if not interaction.client.operations.accepting:
            await interaction.response.send_message(
                "Fishie is preparing to restart. Try again in a moment.", ephemeral=True
            )
            return
        with interaction.client.operations.track("uploads"):
            await self._save(interaction)

    async def _save(self, interaction: discord.Interaction[Fishie]) -> None:
        message = interaction.message
        if message is None or time.monotonic() >= self.expires:
            await interaction.response.send_message(
                "This temporary download expired.", ephemeral=True
            )
            return
        if self.disabled:
            await interaction.response.send_message(
                "These files are already being saved.", ephemeral=True
            )
            return
        eligible = [
            i
            for i in self.post.items
            if self.post.oversized(i) and i.size <= interaction.filesize_limit
        ]
        if not eligible:
            limit = interaction.filesize_limit / 1024**2
            await interaction.response.send_message(
                f"None of the remaining files fit your {limit:g} MiB upload limit. You can still use the temporary links.",
                ephemeral=True,
            )
            return

        self.disabled = True
        self.label = "Saving…"
        self.emoji = loading
        try:
            await interaction.response.defer()
            try:
                await interaction.edit_original_response(view=self.view)
            except discord.HTTPException:
                # Keep the text indicator if Discord rejects the custom emoji.
                self.emoji = None
                with suppress(discord.HTTPException):
                    await interaction.edit_original_response(view=self.view)
            async with interaction.client.media_semaphore, asyncio.timeout(600):
                with ExitStack() as stack:
                    files: list[discord.File] = []
                    DOWNLOADS_ROOT.mkdir(parents=True, exist_ok=True)
                    for item in eligible:
                        assert item.url is not None
                        fp = stack.enter_context(
                            tempfile.TemporaryFile(dir=DOWNLOADS_ROOT)
                        )
                        await read_temporary_media(
                            interaction.client, item.url, item.size, fp
                        )
                        file = discord.File(fp, filename=item.filename)
                        stack.callback(file.close)
                        files.append(file)

                    updated = replace(
                        self.post,
                        items=tuple(
                            replace(i, hosted=None) if i in eligible else i
                            for i in self.post.items
                        ),
                    )
                    color = (
                        getattr(message.components[0], "accent_color", None)
                        if message.components
                        else None
                    )
                    await interaction.edit_original_response(
                        **updated.render(
                            color
                            if color is not None
                            else interaction.client.embedcolor
                        ),
                        attachments=[*message.attachments, *files],
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            if self.view:
                self.view.stop()
        except (TemporaryMediaError, OSError, discord.HTTPException, TimeoutError):
            self.disabled = False
            self.label = "Save using Nitro"
            self.emoji = None
            with suppress(discord.HTTPException):
                await interaction.edit_original_response(view=self.view)
            await interaction.followup.send(
                "I couldn't save the files. The temporary links are unchanged and may have expired.",
                ephemeral=True,
            )
