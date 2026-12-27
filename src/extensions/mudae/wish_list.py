"""Components V2 view for a user's Mudae series wishes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

import discord

from .list_view import MudaeListView, _safe_colour

if TYPE_CHECKING:
    from extensions.context import Context


@dataclass(frozen=True, slots=True)
class SeriesWishEntry:
    """One saved series wish and whether it exists in the scraped catalogue."""

    id: int | None
    name: str
    exact: bool = False


class SeriesWishListView(MudaeListView):
    """Paginate series wishes, showing ten entries on each page."""

    PAGE_SIZE = 10
    disable_single_page = False

    def __init__(
        self,
        ctx: Context,
        entries: Iterable[SeriesWishEntry],
        *,
        timeout: float = 300,
    ) -> None:
        super().__init__(ctx, timeout=timeout)
        self.entries = tuple(entries)
        self._render()

    @property
    def page_count(self) -> int:
        return max(1, (len(self.entries) + self.PAGE_SIZE - 1) // self.PAGE_SIZE)

    @staticmethod
    def _entry_text(entry: SeriesWishEntry) -> str:
        name = discord.utils.escape_mentions(discord.utils.escape_markdown(entry.name))
        id_text = "?" if entry.id is None else str(entry.id)
        marker = "**" if entry.exact else "***"
        return f"`{id_text}` · {marker}{name}{marker}"

    def _render_page(self) -> None:
        self.page %= self.page_count
        start = self.page * self.PAGE_SIZE
        page_entries = self.entries[start : start + self.PAGE_SIZE]
        username = discord.utils.escape_mentions(
            discord.utils.escape_markdown(getattr(self.ctx.author, "name", "User"))
        )
        lines = ["Series wishes:"]
        if page_entries:
            lines.extend(self._entry_text(entry) for entry in page_entries)
        else:
            lines.append("None")

        container = discord.ui.Container(
            discord.ui.TextDisplay(f"## Wished series list for {username}"),
            discord.ui.Separator(),
            discord.ui.TextDisplay("\n".join(lines)),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"-# Page {self.page + 1}/{self.page_count}"),
            accent_color=_safe_colour(self.ctx),
        )
        self.add_item(container)


__all__ = ["SeriesWishEntry", "SeriesWishListView"]
