"""Read the publishers' patch notes and keep each patch independently pageable."""

from __future__ import annotations

import asyncio
import re
import textwrap
import time
from html import unescape
from typing import Any

import aiohttp
import discord
from cachetools import TTLCache
from discord.ext import commands

from extensions.context import Context
from utils.discovery import label
from utils.paginator import LayoutPageModal, LayoutPager

_OVERWATCH = "https://overwatch.blizzard.com/en-us/news/patch-notes/live/"
_PAGE_SIZE = 950
_PAGE_LINES = 15
Patch = tuple[str, str, list[str] | None]
# Cache public batches, never Discord contexts or views.
_CACHE: TTLCache = TTLCache(maxsize=96, ttl=86400)
_ARTICLES: TTLCache = TTLCache(maxsize=192, ttl=3600)
_LOCKS: dict[str, asyncio.Lock] = {}


def _chunks(text: str, limit: int) -> list[str]:
    """Break exceptionally long paragraphs on sentences, then whole words."""
    parts = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        if parts and len(parts[-1]) + len(sentence) < limit:
            parts[-1] += " " + sentence
        elif len(sentence) > limit:
            parts.extend(textwrap.wrap(sentence, limit, break_on_hyphens=False))
        else:
            parts.append(sentence)
    return parts


def _pages(lines: list[tuple[str, str]]) -> list[str]:
    """Keep short sections intact and repeat the heading across long ones."""
    sections: list[tuple[str, list[str]]] = []
    heading = ""
    for kind, raw in lines:
        text = " ".join(raw.split()).strip()
        if not text:
            continue
        if kind == "heading":
            heading = f"**{label(text.strip('[] '), 110)}**"
            continue
        if not sections or sections[-1][0] != heading:
            sections.append((heading, []))
        prefix = "- " if kind == "item" else ""
        limit = _PAGE_SIZE - len(heading) - len(prefix) - 1
        escaped = discord.utils.escape_markdown(text)
        sections[-1][1].extend(prefix + part for part in _chunks(escaped, limit))

    pages: list[str] = []
    for title, body in sections:
        block = title
        for line in body:
            if (
                len(block) + len(line) + 1 > _PAGE_SIZE
                or block.count("\n") + 2 > _PAGE_LINES
            ):
                pages.append(block)
                block = title
            block = f"{block}\n{line}" if block else line
        if (
            pages
            and len(pages[-1]) + len(block) + 2 <= _PAGE_SIZE
            and pages[-1].count("\n") + block.count("\n") + 3 <= _PAGE_LINES
        ):
            pages[-1] += "\n\n" + block
        else:
            pages.append(block)
    return pages


def _steam_lines(body: str) -> list[tuple[str, str]]:
    # Keep section labels and list boundaries; drop BBCode images and markup.
    body = re.sub(r"\[img\b[^\]]*\].*?\[/img\]", "", body, flags=re.I | re.S)
    body = re.sub(r"\[\*\]\s*\[p\]", "[*]", body, flags=re.I).replace("[/*]", "\n")
    body = re.sub(
        r"\[/?(?:p|br|h[1-6]|list|olist|hr)\b[^\]]*\]", "\n", body, flags=re.I
    )
    body = re.sub(
        r"\[/?(?:b|i|u|s|strike|spoiler|dynamiclink|url|quote|previewyoutube|table|tr|td)\b[^\]]*\]",
        "",
        body,
        flags=re.I,
    )
    lines = []
    for line in unescape(body).replace("[*]", "\n- ").replace(r"\[", "[").splitlines():
        line = line.strip()
        if not line or line.strip("- ") == "":
            continue
        if line.startswith(("- ", "• ")):
            lines.append(("item", line[2:]))
        elif (line.startswith("[") and line.endswith("]")) or (
            line.endswith(":") and len(line) < 80
        ):
            lines.append(("heading", line.rstrip(":")))
        else:
            lines.append(("text", line))
    return lines


def _provider(game: str) -> Any:
    # Providers use the common renderers above. Import only the one in use.
    if game == "Valorant":
        from . import valorant_patches as provider
    elif game in {"Overwatch", "Deadlock"}:
        from . import patch_archives as provider
    else:
        from . import steam_patches as provider
    return provider


class PatchArchive:
    """One reader's position in a shared, incrementally fetched archive."""

    def __init__(self, session: aiohttp.ClientSession, game: str) -> None:
        self.session = session
        self.game = game
        self.provider = _provider(game)
        self.notes: list[Patch] = []
        self.urls: set[str] = set()
        self.cursor: Any = None
        self.visited: set[Any] = set()
        self.more = True

    async def _batch(self) -> tuple[list[Patch], Any]:
        key = self.game, self.cursor
        async with _LOCKS.setdefault(self.game, asyncio.Lock()):
            cached = _CACHE.get(key)
            if cached and time.monotonic() - cached[0] < (
                600 if self.cursor is None else 21600
            ):
                return cached[1]
            try:
                result = await self.provider.fetch_batch(self.session, *key)
            except commands.BadArgument:
                if cached:
                    return cached[1]
                raise
            _CACHE[key] = time.monotonic(), result
            return result

    async def prepare(self, index: int) -> bool:
        # Some feeds have stretches of announcements with no patches. Bound
        # work per click, retaining progress so a retry can keep scanning.
        for _ in range(8):
            if index < len(self.notes) or not self.more:
                break
            batch, cursor = await self._batch()
            self.visited.add(self.cursor)
            self.more = cursor is not None and cursor not in self.visited
            self.cursor = cursor
            for note in batch:
                if note[1] not in self.urls:
                    self.urls.add(note[1])
                    self.notes.append(note)
        if index >= len(self.notes):
            if self.more:
                raise commands.BadArgument(
                    "No updates in this batch. Try again to keep looking."
                )
            return False
        title, url, pages = self.notes[index]
        if pages is None:
            async with _LOCKS.setdefault(self.game, asyncio.Lock()):
                pages = _ARTICLES.get(url)
                if not pages:
                    try:
                        pages = await self.provider.fetch_pages(
                            self.session, self.game, url
                        )
                    except commands.BadArgument:
                        pages = None
                    if pages:
                        _ARTICLES[url] = pages
                    else:
                        # A missing article must not block access to older dates.
                        # Keep this fallback local so future readers can retry.
                        pages = ["Open the title above to read this patch."]
            self.notes[index] = title, url, pages
        return True


def patch_pager(ctx: Context, archive: PatchArchive) -> LayoutPager:
    """The outer Fishie controls browse dates. The inner row reads one patch."""
    notes = archive.notes
    game = archive.game

    class Pages:
        patch = 0
        part = 0

        def get_max_pages(self) -> int:
            # One extra position lets Next fetch the next batch without
            # inventing a total. LayoutPager wraps at the confirmed end.
            return len(notes) + int(archive.more)

        async def prepare_page(self, page: int) -> bool:
            return await archive.prepare(page)

        def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
            if self.patch != page_number:
                self.patch, self.part = page_number, 0
            title, url, pages = notes[self.patch]
            assert pages
            ui = discord.ui
            items: list[discord.ui.Item[Any]] = [
                ui.TextDisplay(f"## [{game} · {label(title)}]({url})"),
                ui.Separator(),
                ui.TextDisplay(pages[self.part]),
            ]
            if len(pages) > 1:
                items.append(ui.ActionRow(PageButton(-1), PageButton(0), PageButton(1)))
            total = "" if archive.more else f"/{len(notes)}"
            items.append(ui.TextDisplay(f"-# Patch {self.patch + 1}{total}"))
            return items

    class PageButton(discord.ui.Button[LayoutPager]):
        def __init__(self, step: int):
            self.patch = source.patch
            self.count = len(notes[self.patch][2] or ())
            self.ctx = ctx
            title = {
                -1: "Previous",
                0: f"Page {source.part + 1}/{self.count}",
                1: "Next",
            }
            super().__init__(label=title[step])
            self.step = step

        async def callback(self, interaction: discord.Interaction) -> None:
            if not self.step:
                await interaction.response.send_modal(LayoutPageModal(self, self.count))
                return
            await self._set_layout_page(interaction, source.part + self.step)

        async def _set_layout_page(
            self, interaction: discord.Interaction, page: int
        ) -> None:
            # A jump modal can outlive the patch it was opened on.
            pager = self.view
            if pager is None or pager.is_finished() or source.patch != self.patch:
                if not interaction.response.is_done():
                    await interaction.response.defer()
                return
            source.part = page % self.count
            await pager._edit_from_interaction(interaction)

    class PatchPager(LayoutPager):
        async def _set_layout_page(
            self, interaction: discord.Interaction, page: int
        ) -> None:
            if not interaction.response.is_done():
                await interaction.response.defer()
            async with navigation:
                if self.is_finished():
                    return
                try:
                    await super()._set_layout_page(interaction, page)
                except commands.BadArgument as error:
                    await interaction.followup.send(
                        str(error),
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )

        async def _previous_page(self, interaction: discord.Interaction) -> None:
            # Previous wraps within the known archive, never requests newer
            # batches just because the user wanted to go back one page.
            await self._set_layout_page(interaction, (self.page - 1) % len(notes))

        async def on_timeout(self) -> None:
            for item in self.walk_children():
                if isinstance(item, PageButton):
                    item.disabled = True
            await super().on_timeout()

    navigation = asyncio.Lock()
    source = Pages()
    return PatchPager(source, ctx=ctx)


async def show_patches(ctx: Context, game: str) -> None:
    async with ctx.typing():
        archive = PatchArchive(ctx.session, game)
        if not await archive.prepare(0):
            raise commands.BadArgument(f"I couldn't find any {game} patch notes.")
        await patch_pager(ctx, archive).start()
