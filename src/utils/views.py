from __future__ import annotations

from typing import TYPE_CHECKING, Any, Optional, Protocol

import discord
from discord.ext import commands
from discord.interactions import Interaction

if TYPE_CHECKING:
    from extensions.context import Context


async def check_list_owner(interaction: Interaction, user_id: int) -> bool:
    if interaction.user.id == user_id:
        return True
    await interaction.response.send_message(
        "Only the person who opened this list can use its controls.",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    return False


async def delete_panel(view: discord.ui.LayoutView, interaction: Interaction) -> None:
    await interaction.response.defer()
    if message := getattr(view, "message", None):
        await message.delete()
    else:
        await interaction.delete_original_response()
    view.stop()


class ChannelAction(Protocol):
    async def __call__(self, interaction: Interaction) -> None: ...


class ChannelPages(discord.ui.LayoutView):
    """Three 25-option menus per page. The owning view handles authorization."""

    channels: list[discord.TextChannel]
    page: int = 0

    @property
    def page_count(self) -> int:
        return max(1, (len(self.channels) + 74) // 75)

    def _render(self) -> None:
        raise NotImplementedError

    def _render_channels(
        self,
        label: str,
        *,
        select: ChannelAction,
        current: ChannelAction | discord.ui.Button,
        back: ChannelAction,
        quit: ChannelAction,
        multiple: bool = False,
        accent: int | None = None,
    ) -> None:
        self.clear_items()
        container = discord.ui.Container(
            discord.ui.TextDisplay(
                f"## Choose {label} channel\n"
                f"Page {self.page + 1}/{self.page_count} · {len(self.channels)} channels"
            ),
            accent_color=accent,
        )
        channels = self.channels[self.page * 75 : (self.page + 1) * 75]
        for offset in range(0, len(channels), 25):
            options = [
                discord.SelectOption(
                    label=ch.name[:100],
                    value=str(ch.id),
                    description=f"Position {ch.position}",
                )
                for ch in channels[offset : offset + 25]
            ]
            menu = discord.ui.Select(
                placeholder="Choose a text channel",
                max_values=len(options) if multiple else 1,
                options=options,
            )
            menu.callback = select
            container.add_item(discord.ui.ActionRow(menu))

        def button(label: str, action: ChannelAction) -> discord.ui.Button:
            item = discord.ui.Button(label=label, style=discord.ButtonStyle.secondary)
            item.callback = action
            return item

        container.add_item(
            discord.ui.ActionRow(
                button("<", self._previous),
                button(">", self._next),
                current
                if isinstance(current, discord.ui.Button)
                else button("Set current channel", current),
                button("Back", back),
                button("Quit", quit),
            )
        )
        self.add_item(container)

    async def _step(self, interaction: Interaction, delta: int) -> None:
        self.page = (self.page + delta) % self.page_count
        self._render()
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _previous(self, interaction: Interaction) -> None:
        await self._step(interaction, -1)

    async def _next(self, interaction: Interaction) -> None:
        await self._step(interaction, 1)


class ImageCard(discord.ui.LayoutView):
    """Display an attached image with an optional heading."""

    def __init__(self, ctx: Context, file: discord.File, *, title: str = "") -> None:
        super().__init__(timeout=None)
        container = discord.ui.Container(accent_color=ctx.embedcolor)
        if title:
            container.add_item(discord.ui.TextDisplay(f"## {title}"))
        item = discord.MediaGalleryItem(
            file, description=file.description[:256] if file.description else None
        )
        container.add_item(discord.ui.MediaGallery(item))
        self.add_item(container)


class MessageCard(discord.ui.LayoutView):
    """A compact Components V2 response, with room for inline controls."""

    def __init__(
        self,
        ctx: Context,
        title: str,
        body: str,
        *,
        footer: str = "",
        timeout: float | None = None,
    ) -> None:
        super().__init__(timeout=timeout)
        self.container = discord.ui.Container(
            discord.ui.TextDisplay(f"## {title}"),
            discord.ui.TextDisplay(body),
            accent_color=ctx.embedcolor,
        )
        if footer:
            self.container.add_item(discord.ui.Separator())
            self.container.add_item(discord.ui.TextDisplay(f"-# {footer}"))
        self.add_item(self.container)


def notice_kwargs(ctx: Context, message: str) -> dict[str, Any]:
    """Keep validation and interaction notices in the command's chosen style."""
    command = getattr(ctx, "command", None)
    root = getattr(command, "root_parent", None) or command
    title = getattr(root, "extras", {}).get("notice_title")
    if title:
        return {"view": MessageCard(ctx, title, message)}
    return {"content": message}


def control_error(error: Exception) -> str:
    if isinstance(error, (commands.UserInputError, commands.CheckFailure)) and str(
        error
    ):
        return str(error)
    return "That didn't work. Try running the command again."


async def _view_error(
    view: AuthorView | AuthorLayoutView, interaction: Interaction, error: Exception
) -> None:
    ctx = view.ctx
    ctx.bot.logger.info(
        "View %s errored for user_id=%s command=%s",
        type(view).__name__,
        ctx.author.id,
        getattr(ctx.command, "qualified_name", None),
    )
    await ctx.bot.log_error(error, context=ctx, interaction=interaction)
    message = control_error(error)
    mentions = discord.AllowedMentions.none()
    try:
        await interaction.response.send_message(
            message, ephemeral=True, allowed_mentions=mentions
        )
    except discord.InteractionResponded:
        await interaction.followup.send(
            content=message, ephemeral=True, allowed_mentions=mentions
        )


class AuthorView(discord.ui.View):
    def __init__(
        self, ctx: Context, *, timeout: float | None = None, allow_owner: bool = False
    ):
        super().__init__(timeout=timeout)

        self.message: Optional[discord.Message] = None
        self.ctx = ctx
        self.allow_owner = allow_owner

    def disable_all(self) -> None:
        for item in self.children:
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message:
            await self.message.edit(view=self)

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user and (
            interaction.user.id == self.ctx.author.id
            or self.allow_owner
            and interaction.user.id == self.ctx.bot.config["ids"]["owner_id"]
        ):
            return True
        await interaction.response.send_message(
            "Run the command yourself to use these controls.",
            ephemeral=True,
        )
        return False

    async def on_error(self, interaction: Interaction, error: Exception, _):
        await _view_error(self, interaction, error)


class AuthorLayoutView(discord.ui.LayoutView):
    """Components V2 counterpart to :class:`AuthorView`.

    Settings panels use this base so their status text, controls, and
    selectors are always sent as a Components V2 layout while retaining the
    same author-only interaction and timeout behavior as the older views.
    """

    def __init__(self, ctx: Context, *, timeout: Optional[float] = None):
        super().__init__(timeout=timeout)
        self.message: Optional[discord.Message] = None
        self.ctx = ctx

    def disable_all(self) -> None:
        for item in self.walk_children():
            if isinstance(item, (discord.ui.Button, discord.ui.Select)):
                item.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message:
            await self.message.edit(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            "Only the person who opened this setting can use it.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def on_error(self, interaction: Interaction, error: Exception, _item) -> None:
        await _view_error(self, interaction, error)
