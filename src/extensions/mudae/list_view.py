"""Shared controls for the Mudae Components V2 lists."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

import discord

from utils.views import check_list_owner

if TYPE_CHECKING:
    from extensions.context import Context


def _safe_colour(ctx: Context) -> discord.Colour | int:
    value = getattr(ctx, "embedcolor", None)
    if value is None:
        bot = getattr(ctx, "bot", None)
        value = getattr(bot, "embedcolor", discord.Colour.blurple())
    return value


class TimedListControls(discord.ui.LayoutView):
    def __init__(self, ctx: Context, *, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.ctx = ctx
        self.message: discord.Message | None = None
        self._buttons: list[discord.ui.Button] = []
        self._edit_options: dict[str, Any] = {
            "allowed_mentions": discord.AllowedMentions.none()
        }

    async def on_timeout(self) -> None:
        for button in self._buttons:
            button.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self, **self._edit_options)
            except discord.HTTPException:
                pass


class MudaeListView(TimedListControls, ABC):
    page = 0
    disable_single_page = True

    @property
    @abstractmethod
    def page_count(self) -> int: ...

    @abstractmethod
    def _render_page(self) -> None: ...

    def _turn_page(self, step: int) -> None:
        self.page = (self.page + step) % self.page_count

    def _render(self) -> None:
        self.clear_items()
        self._buttons.clear()
        self._render_page()
        disabled = self.disable_single_page and self.page_count <= 1
        previous = discord.ui.Button(
            label="<", style=discord.ButtonStyle.secondary, disabled=disabled
        )
        next_button = discord.ui.Button(
            label=">", style=discord.ButtonStyle.secondary, disabled=disabled
        )

        async def previous_callback(interaction: discord.Interaction) -> None:
            self._turn_page(-1)
            await self._edit_from_interaction(interaction)

        async def next_callback(interaction: discord.Interaction) -> None:
            self._turn_page(1)
            await self._edit_from_interaction(interaction)

        previous.callback = previous_callback
        next_button.callback = next_callback
        self._buttons.extend((previous, next_button))
        self.add_item(discord.ui.ActionRow(previous, next_button))

    async def _edit_from_interaction(self, interaction: discord.Interaction) -> None:
        self._render()
        if interaction.response.is_done():
            if self.message is not None:
                await self.message.edit(view=self, **self._edit_options)
            return
        await interaction.response.edit_message(view=self, **self._edit_options)

    async def start(self, *, ephemeral: bool = False) -> None:
        self.message = await self.ctx.send(
            view=self,
            ephemeral=ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_list_owner(interaction, self.ctx.author.id)
