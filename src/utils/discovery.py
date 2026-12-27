"""Shared results and bounded service requests for catalog lookups."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord.ext import commands

from .network import read_bounded_response
from .paginator import LayoutPager

if TYPE_CHECKING:
    from extensions.context import Context


class LookupUnavailable(commands.BadArgument):
    """A temporary service failure, distinct from a rate limit or a missing item."""


def label(value: object, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: limit - 1] + "…"
    return discord.utils.escape_markdown(text).replace("[", "［").replace("]", "］")


async def lookup(
    session: aiohttp.ClientSession,
    service: str,
    url: str,
    *,
    html: bool = False,
    method: str = "GET",
    **options: Any,
) -> Any:
    """Only for fixed service endpoints, never for a user-supplied media URL."""
    try:
        async with session.request(
            method,
            url,
            allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=12),
            headers={
                "User-Agent": "Fishie Discord bot (https://crygup.com)",
                **options.pop("headers", {}),
            },
            **options,
        ) as response:
            if response.status == 429:
                raise commands.BadArgument(
                    f"{service} is rate limited. Try again in a minute."
                )
            if response.status == 404:
                raise commands.BadArgument(f"No public result found on {service}.")
            if 500 <= response.status < 600:
                raise LookupUnavailable(f"{service} is unavailable right now. Please try again later.")
            if response.status != 200:
                raise ValueError
            body = await read_bounded_response(response, 8 * 1024 * 1024)
            if html:
                return body.decode("utf-8", "replace")
            data = await asyncio.to_thread(json.loads, body)
            if not isinstance(data, (dict, list)) or (
                isinstance(data, dict) and data.get("errors")
            ):
                raise ValueError
            return data
    except (aiohttp.ClientError, TimeoutError):
        raise LookupUnavailable(
            f"{service} is unavailable right now. Please try again later."
        ) from None
    except ValueError:
        raise commands.BadArgument(
            f"{service} is unavailable right now. Please try again later."
        ) from None


class Results:
    def __init__(
        self,
        title: str,
        rows: list[str],
        *,
        details: str = "",
        footer: str = "",
        image: str = "",
        thumbnail: str = "",
        links: tuple[tuple[str, discord.PartialEmoji, str], ...] = (),
        per_page: int = 10,
    ):
        self.title = title
        self.rows = rows
        self.details = details
        self.footer = footer
        self.image = image
        self.thumbnail = thumbnail
        self.links = links
        self.per_page = per_page

    def get_max_pages(self) -> int:
        return max(1, (len(self.rows) + self.per_page - 1) // self.per_page)

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        ui = discord.ui
        header = [ui.TextDisplay(f"## {self.title}")]
        if self.details:
            header.append(ui.TextDisplay(self.details))
        items: list[discord.ui.Item[Any]] = []
        if self.thumbnail:
            items.append(ui.Section(*header, accessory=ui.Thumbnail(self.thumbnail)))
        else:
            items.extend(header)
        if self.image:
            items.append(ui.MediaGallery(discord.MediaGalleryItem(self.image)))
        start = page_number * self.per_page
        rows = self.rows[start : start + self.per_page]
        if rows:
            items.extend([ui.Separator(), ui.TextDisplay("\n".join(rows))])
        count = self.get_max_pages()
        page = f"Page {page_number+1:,}/{count:,}" if count > 1 else ""
        footer = " · ".join(filter(None, (page, self.footer)))
        if self.links:
            buttons = [
                ui.Button(label=name, emoji=emoji, url=url)
                for name, emoji, url in self.links
            ]
            items.extend([ui.Separator(), ui.ActionRow(*buttons)])
        if footer:
            items.extend([ui.Separator(), ui.TextDisplay(f"-# {footer}")])
        return items

    async def send(self, ctx: Context) -> None:
        await LayoutPager(self, ctx=ctx).start()
