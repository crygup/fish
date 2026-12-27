from __future__ import annotations

import asyncio
import datetime
import random
import re
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Protocol,
    Tuple,
    cast,
    runtime_checkable,
)

import discord
from dateutil.parser import parse
from discord.ext import commands, menus

from .emojis import fish_check
from .vars import Review
from .views import control_error, delete_panel, notice_kwargs

if TYPE_CHECKING:
    from extensions.context import Context


@runtime_checkable
class Disableable(Protocol):
    disabled: bool


class HistoryImage(NamedTuple):
    url: str
    created_at: datetime.datetime
    id: int
    key: str


class Pager(discord.ui.View):
    def __init__(
        self,
        source: menus.PageSource,
        *,
        ctx: Context,
        check_embeds: bool = True,
        compact: bool = False,
        delete_page: Callable[[HistoryImage], Awaitable[bool]] | None = None,
        delete_prompt: str = "Delete this saved entry?",
        privacy_subjects: tuple[tuple[str, int], ...] = (),
        privacy_category: str | None = None,
    ):
        super().__init__()
        self.source: menus.PageSource = source
        self.check_embeds: bool = check_embeds
        self.ctx: Context = ctx
        self.message: Optional[discord.Message] = None
        self.current_page: int = 0
        self.compact: bool = compact
        self.input_lock = asyncio.Lock()
        self.delete_page = delete_page
        self.delete_prompt = delete_prompt
        self.privacy_subjects = privacy_subjects
        self.privacy_category = privacy_category
        self.check_discrim = privacy_category == "username" and any(
            scope == "user" and ctx.bot.db_cache.history_visible_to(subject, ctx.author.id, "discrim")
            for scope, subject in privacy_subjects
        )
        if self.delete_page is not None:
            self.stop_pages.style = discord.ButtonStyle.danger

    def disable_all(self) -> None:
        for button in self.children:
            if isinstance(button, Disableable):
                button.disabled = True

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message:
            await self.message.edit(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def show_checked_page(
        self, interaction: discord.Interaction, page_number: int
    ) -> None:
        max_pages = self.source.get_max_pages()
        if max_pages is not None and max_pages > 0:
            page_number %= max_pages
        if max_pages is None or max_pages > 0:
            try:
                await self.show_page(interaction, page_number)
                return
            except IndexError:
                pass

        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        await send(
            "That page does not exist.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _update_labels(self, page_number: int) -> None:
        if self.delete_page is not None:
            # A late click on the previous image must not select the new row.
            self.stop_pages.custom_id = f"history-delete:{self.id}:{page_number}"
        self.go_to_next_page.disabled = False
        self.go_to_previous_page.disabled = False
        self.go_to_random_page.disabled = False
        self.go_to_number_page.disabled = False

        max_pages = self.source.get_max_pages()
        if max_pages is not None:
            if max_pages <= 1:
                self.go_to_random_page.disabled = True
                self.go_to_number_page.disabled = True
        else:
            self.go_to_random_page.disabled = True

    async def start(self, ctx: Context, e=False):
        await self.source._prepare_once()
        page = await self.source.get_page(0)
        kwargs = await self._get_kwargs_from_page(page)
        self._update_labels(0)
        kwargs["allowed_mentions"] = discord.AllowedMentions.none()
        self.message = await self.ctx.send(**kwargs, view=self, ephemeral=e)

    async def _get_kwargs_from_page(self, page: int) -> Dict[str, Any]:
        value = await discord.utils.maybe_coroutine(self.source.format_page, self, page)
        if isinstance(value, dict):
            return value
        elif isinstance(value, str):
            return {"content": value, "embed": None}
        elif isinstance(value, discord.Embed):
            return {"embed": value, "content": None}
        else:
            return {}

    async def show_page(
        self, interaction: discord.Interaction, page_number: int
    ) -> None:
        async with self.input_lock:
            if self.is_finished():
                if not interaction.response.is_done():
                    await interaction.response.defer()
                return
            page = await self.source.get_page(page_number)
            self.current_page = page_number
            kwargs = await self._get_kwargs_from_page(page)
            self._update_labels(page_number)
            if kwargs:
                kwargs["allowed_mentions"] = discord.AllowedMentions.none()
                if interaction.response.is_done():
                    if self.message:
                        await self.message.edit(**kwargs, view=self)
                else:
                    await interaction.response.edit_message(**kwargs, view=self)

    async def _close_history(self) -> None:
        self.stop()
        if self.message is not None:
            try:
                await self.message.edit(
                    content="Saved data has changed. Run the command again to view the current history.",
                    embed=None,
                    attachments=[],
                    view=None,
                )
            except discord.NotFound:
                pass

    async def _unavailable(self, interaction: discord.Interaction) -> str | None:
        expired = "These controls have expired. Run the command again."
        if self.is_finished():
            return expired
        if interaction.user and interaction.user.id == self.ctx.author.id:
            # A history page source may hold rows fetched before a deletion.
            # Invalidate that snapshot instead of serving removed data again.
            if self.privacy_subjects:
                changed = await self.ctx.bot.pool.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM privacy_deletions d "
                    "JOIN unnest($2::text[], $3::bigint[]) s(scope, subject_id) "
                    "ON d.scope=s.scope AND d.subject_id=s.subject_id "
                    "WHERE d.created_at >= $1 OR d.restored_at >= $1)",
                    self.ctx.message.created_at,
                    [scope for scope, _ in self.privacy_subjects],
                    [subject for _, subject in self.privacy_subjects],
                )
                if self.is_finished():
                    return expired
                cache = self.ctx.bot.db_cache
                for scope, subject in self.privacy_subjects:
                    if scope == "user" and not cache.history_visible_to(
                        subject, interaction.user.id, self.privacy_category
                    ):
                        changed = True
                    if (
                        scope == "user"
                        and self.check_discrim
                        and not cache.history_visible_to(
                            subject, interaction.user.id, "discrim"
                        )
                    ):
                        changed = True
                    if (
                        scope == "guild"
                        and ("user", interaction.user.id) not in self.privacy_subjects
                    ):
                        guild = self.ctx.bot.get_guild(subject)
                        if guild is None or not cache.guild_history_visible_to(
                            guild, interaction.user.id
                        ):
                            changed = True
                if changed:
                    await self._close_history()
                    return "Saved data has changed. Run the command again."
            return None
        return "Run the command yourself to use these controls."

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.input_lock.locked():
            error = "This page is changing. Try again in a moment."
        else:
            async with self.input_lock:
                error = await self._unavailable(interaction)
        if not error:
            return True
        send = (
            interaction.followup.send
            if interaction.response.is_done()
            else interaction.response.send_message
        )
        await send(
            error,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    @discord.ui.button(label="<", style=discord.ButtonStyle.secondary)
    async def go_to_previous_page(self, interaction: discord.Interaction, __):
        await self.show_checked_page(interaction, self.current_page - 1)

    @discord.ui.button(label=">", style=discord.ButtonStyle.secondary)
    async def go_to_next_page(self, interaction: discord.Interaction, __):
        await self.show_checked_page(interaction, self.current_page + 1)

    @discord.ui.button(emoji="\U0001f500", style=discord.ButtonStyle.secondary)
    async def go_to_random_page(self, interaction: discord.Interaction, __):
        """Jump to a random page without repeating the current page when possible."""
        maximum = self.source.get_max_pages()
        if maximum is None or maximum <= 1:
            await interaction.response.send_message(
                "There are no other pages to choose from.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        choices = [page for page in range(maximum) if page != self.current_page]
        await self.show_checked_page(interaction, random.choice(choices))

    @discord.ui.button(label="#", style=discord.ButtonStyle.secondary)
    async def go_to_number_page(self, interaction: discord.Interaction, __):
        max_pages = self.source.get_max_pages()
        menu = self

        class GoPage(discord.ui.Modal, title="Go to page"):
            stuff = discord.ui.TextInput(
                label=f"Enter a number (1/{max_pages})",
                min_length=0,
                max_length=8,
                required=True,
                style=discord.TextStyle.short,
            )

            async def on_submit(self, interaction: discord.Interaction) -> None:
                if self.stuff.value.isdecimal():
                    page = int(self.stuff.value)
                else:
                    await interaction.response.send_message(
                        "Please enter a valid number",
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return

                if max_pages and page > max_pages or page < 1:
                    await interaction.response.send_message(
                        f"Page **{page}** does not exist",
                        ephemeral=True,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return

                await interaction.response.defer()
                if await menu.interaction_check(interaction):
                    await menu.show_page(interaction, page - 1)

        await interaction.response.send_modal(GoPage())

    @discord.ui.button(emoji="\U0001f5d1\ufe0f", style=discord.ButtonStyle.secondary)
    async def stop_pages(self, interaction: discord.Interaction, __):
        if self.delete_page is not None:
            if (interaction.data or {}).get("custom_id") != self.stop_pages.custom_id:
                await interaction.response.send_message(
                    "This page has changed. Select the entry again.", ephemeral=True
                )
                return
            await self._confirm_page_delete(interaction)
            return
        self.stop()
        await interaction.response.defer()
        if self.message:
            await self.message.delete()
        else:
            await interaction.delete_original_response()
        if self.ctx.message:
            try:
                await self.ctx.message.add_reaction(fish_check)
            except discord.HTTPException:
                pass

    async def _confirm_page_delete(self, interaction: discord.Interaction) -> None:
        """Ask before deleting the database row represented by this page."""
        delete_page = self.delete_page
        if delete_page is None:
            return
        pager = self
        page_number = self.current_page
        entries = cast(AvatarsPageSource, self.source).entries
        entry = entries[page_number]

        class DeletePageConfirmation(discord.ui.View):
            def __init__(self) -> None:
                super().__init__(timeout=60)

            async def interaction_check(
                self, confirmation: discord.Interaction
            ) -> bool:
                if confirmation.user.id == pager.ctx.author.id:
                    return True
                await confirmation.response.send_message(
                    "This confirmation dialog is not for you.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return False

            @discord.ui.button(label="Delete", style=discord.ButtonStyle.danger)
            async def confirm_delete(
                self,
                confirmation: discord.Interaction,
                _button: discord.ui.Button,
            ) -> None:
                if self.is_finished():
                    await confirmation.response.defer()
                    return
                self.stop()
                await confirmation.response.defer()
                async with pager.input_lock:
                    error = await pager._unavailable(confirmation)
                    if not error and (
                        pager.current_page != page_number
                        or page_number >= len(entries)
                        or entries[page_number] is not entry
                        or pager.delete_page is not delete_page
                    ):
                        error = "The selected history entry changed. Open a new confirmation."
                    if not error:
                        try:
                            deleted = await delete_page(entry)
                        except commands.MissingPermissions as exc:
                            error = control_error(exc)
                        else:
                            if deleted:
                                entries.remove(entry)
                            else:
                                error = "That history entry no longer exists."
                            await pager._close_history()
                await confirmation.edit_original_response(
                    content=error or "Entry deleted.", view=None
                )

            @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
            async def cancel_delete(
                self,
                confirmation: discord.Interaction,
                _button: discord.ui.Button,
            ) -> None:
                if self.is_finished():
                    await confirmation.response.defer()
                    return
                self.stop()
                await confirmation.response.edit_message(
                    content="Deletion cancelled.",
                    view=None,
                )

        await interaction.response.send_message(
            self.delete_prompt,
            view=DeletePageConfirmation(),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class LayoutPageSource(Protocol):
    """Source contract for Components V2 paginators."""

    def get_max_pages(self) -> int: ...

    def format_page(self, page_number: int) -> Iterable[discord.ui.Item[Any]]: ...


class LayoutPageModal(discord.ui.Modal, title="Go to page"):
    """Shared page-number modal for Components V2 paginators."""

    def __init__(self, paginator: Any, page_count: int) -> None:
        super().__init__()
        self.paginator = paginator
        self.page_count = page_count
        self.page = discord.ui.TextInput(
            label=f"Page number (1 to {page_count})",
            min_length=1,
            max_length=8,
            required=True,
            style=discord.TextStyle.short,
        )
        self.add_item(self.page)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.paginator.ctx.author.id:
            await interaction.response.send_message(
                **notice_kwargs(
                    self.paginator.ctx,
                    "Run the command yourself to use these controls.",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        value = str(self.page.value).strip()
        page = int(value) if value.isdecimal() else 0
        if not 1 <= page <= self.page_count:
            await interaction.response.send_message(
                **notice_kwargs(
                    self.paginator.ctx,
                    f"Enter a page number from 1 to {self.page_count}.",
                ),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        # Modal submissions cannot use ``edit_message`` as their initial
        # response. Defer first so the shared paginator can edit its original
        # message through the interaction webhook.
        await interaction.response.defer()
        await self.paginator._set_layout_page(interaction, page - 1)


def build_layout_pagination_row(
    *,
    page: int,
    page_count: int,
    previous: Callable[[discord.Interaction], Any],
    next_page: Callable[[discord.Interaction], Any],
    shuffle: Callable[[discord.Interaction], Any],
    go_to_page: Callable[[discord.Interaction], Any],
    trash: Callable[[discord.Interaction], Any],
) -> tuple[discord.ui.ActionRow, tuple[discord.ui.Button, ...]]:
    """Build the shared Components V2 navigation row.

    The returned buttons are also exposed so a parent view can disable them on
    timeout. The order is always ``<``, ``>``, shuffle, ``#``, and trash.
    """

    previous_button = discord.ui.Button(
        label="<",
        style=discord.ButtonStyle.secondary,
    )
    next_button = discord.ui.Button(
        label=">",
        style=discord.ButtonStyle.secondary,
    )
    shuffle_button = discord.ui.Button(
        emoji="\U0001f500",
        style=discord.ButtonStyle.secondary,
        disabled=page_count <= 1,
    )
    page_button = discord.ui.Button(
        label="#",
        style=discord.ButtonStyle.secondary,
        disabled=page_count <= 1,
    )
    trash_button = discord.ui.Button(
        emoji="\U0001f5d1\ufe0f",
        style=discord.ButtonStyle.secondary,
    )
    previous_button.callback = cast(Any, previous)
    next_button.callback = cast(Any, next_page)
    shuffle_button.callback = cast(Any, shuffle)
    page_button.callback = cast(Any, go_to_page)
    trash_button.callback = cast(Any, trash)
    buttons = (
        previous_button,
        next_button,
        shuffle_button,
        page_button,
        trash_button,
    )
    return discord.ui.ActionRow(*buttons), buttons


class LayoutPager(discord.ui.LayoutView):
    """Reusable Components V2 paginator for already-loaded page data."""

    def __init__(
        self,
        source: LayoutPageSource,
        *,
        ctx: Context,
        accent_color: discord.Colour | int | None = None,
        timeout: float = 300,
        controls_inside: bool = False,
    ) -> None:
        super().__init__(timeout=timeout)
        self.controls_inside = controls_inside
        self.source = source
        self.ctx = ctx
        default_accent = getattr(ctx, "embedcolor", ctx.bot.embedcolor)
        self.accent_color = default_accent if accent_color is None else accent_color
        self.page = 0
        self.message: discord.Message | None = None
        self._navigation_buttons: tuple[discord.ui.Button, ...] = ()
        self._render()

    @property
    def page_count(self) -> int:
        return max(0, int(self.source.get_max_pages()))

    def _page_items(self) -> list[discord.ui.Item[Any]]:
        if self.page_count == 0:
            return list(self.source.format_page(0))
        return list(self.source.format_page(self.page))

    def _render(self) -> None:
        self.clear_items()
        children = self._page_items()
        if not children:
            children = [discord.ui.TextDisplay("No pages are available.")]
        container = discord.ui.Container(*children, accent_color=self.accent_color)
        self.add_item(container)
        if self.page_count > 1:
            row, buttons = build_layout_pagination_row(
                page=self.page,
                page_count=self.page_count,
                previous=self._previous_page,
                next_page=self._next_page,
                shuffle=self._shuffle_page,
                go_to_page=self._open_page_modal,
                trash=self._delete,
            )
            self._navigation_buttons = buttons
            if self.controls_inside:
                container.add_item(row)
            else:
                self.add_item(row)
        else:
            self._navigation_buttons = ()

    async def _prepare_page(self, page: int) -> bool:
        """Allow a page source to lazily prepare content before rendering."""
        prepare = getattr(self.source, "prepare_page", None)
        if prepare is None:
            return True
        result = await discord.utils.maybe_coroutine(prepare, page)
        return result is not False

    async def _send_page_error(self, interaction: discord.Interaction) -> None:
        notice = notice_kwargs(self.ctx, "That page does not exist.")
        if interaction.response.is_done():
            await interaction.followup.send(
                **notice,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.send_message(
                **notice,
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def start(self, _ctx: Context | None = None, *, e: bool = False) -> None:
        await self._prepare_page(0)
        self._render()
        self.message = await self.ctx.send(
            view=self,
            ephemeral=e,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _edit_from_interaction(self, interaction: discord.Interaction) -> None:
        self._render()
        if interaction.response.is_done():
            if self.message:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.edit_original_response(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        else:
            await interaction.response.edit_message(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _set_layout_page(
        self, interaction: discord.Interaction, page: int
    ) -> None:
        # A page source may need to fetch data before it can render the page
        # (for example, the films paginator loads a later Letterboxd diary
        # page on demand).  Discord only gives component interactions a few
        # seconds to be acknowledged, so defer before doing any lazy work.
        # Modal submissions are already deferred by ``LayoutPageModal`` and
        # must not be acknowledged twice.
        if not interaction.response.is_done():
            await interaction.response.defer()

        page_count = self.page_count
        if page_count <= 0:
            await self._send_page_error(interaction)
            return
        page %= page_count
        requested_page = page
        if not await self._prepare_page(page):
            page_count = self.page_count
            if page_count <= 0:
                await self._send_page_error(interaction)
                return
            page %= page_count
            # A lazy source may discover that its original upper bound was
            # too large (Films does this after probing an empty final diary
            # page).  Prepare the normalized page again before rendering it.
            # If the requested page itself is unavailable, leave the current
            # page visible and report the failure instead of rendering stale
            # or empty content as though the navigation succeeded.
            if page == requested_page or not await self._prepare_page(page):
                await self._send_page_error(interaction)
                return
        self.page = page
        await self._edit_from_interaction(interaction)

    async def _previous_page(self, interaction: discord.Interaction) -> None:
        if self.page_count:
            await self._set_layout_page(interaction, (self.page - 1) % self.page_count)

    async def _next_page(self, interaction: discord.Interaction) -> None:
        if self.page_count:
            await self._set_layout_page(interaction, (self.page + 1) % self.page_count)

    async def _shuffle_page(self, interaction: discord.Interaction) -> None:
        if self.page_count <= 1:
            await interaction.response.send_message(
                "There are no other pages to choose from.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        choices = [index for index in range(self.page_count) if index != self.page]
        await self._set_layout_page(interaction, random.choice(choices))

    async def _open_page_modal(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(LayoutPageModal(self, self.page_count))

    async def _delete(self, interaction: discord.Interaction) -> None:
        await delete_panel(self, interaction)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            **notice_kwargs(
                self.ctx,
                "Run the command yourself to use these controls.",
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        _item: discord.ui.Item[Any] | None = None,
    ) -> None:
        """Log component failures and acknowledge the interaction."""
        self.ctx.bot.logger.info(
            "Layout paginator %s errored for user_id=%s",
            type(self).__name__,
            self.ctx.author.id,
        )
        try:
            await self.ctx.bot.log_error(
                error,
                context=self.ctx,
                interaction=interaction,
            )
        except Exception:
            self.ctx.bot.logger.exception("Could not send paginator error report")

        message = control_error(error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send(
                    **notice_kwargs(self.ctx, message),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            else:
                await interaction.response.send_message(
                    **notice_kwargs(self.ctx, message),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.DiscordException:
            self.ctx.bot.logger.exception("Could not acknowledge paginator error")

    async def on_timeout(self) -> None:
        for button in self._navigation_buttons:
            button.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


class ReviewPageSource:
    """ReviewDB pages for ``userinfo`` and ``user reviews``."""

    def __init__(self, entries: List[Review], *, user_label: str):
        self.entries = entries
        self.user_label = user_label

    def get_max_pages(self) -> int:
        return len(self.entries)

    def format_page(self, page_number: int) -> Iterable[discord.ui.Item[Any]]:
        if not self.entries:
            return [
                discord.ui.TextDisplay(f"## Reviews for {self.user_label}"),
                discord.ui.Separator(),
                discord.ui.TextDisplay("This user has no reviews."),
            ]
        review = self.entries[page_number]
        author = review.sender
        author_name = discord.utils.escape_mentions(
            discord.utils.escape_markdown(author.username)
        )
        comment = discord.utils.escape_mentions(review.comment or "No review text.")
        text = (
            f"## Review by {author_name}\n"
            f"{comment}\n\n"
            f"-# Page {page_number + 1}/{len(self.entries)} · Review ID: {review.id}\n"
            f"-# Reviewed <t:{review.timestamp}:D> · Data from ReviewDB"
        )
        if author.profilePhoto:
            return [
                discord.ui.Section(
                    discord.ui.TextDisplay(text),
                    accessory=discord.ui.Thumbnail(author.profilePhoto),
                )
            ]
        return [discord.ui.TextDisplay(text)]


class FieldPageSource(menus.ListPageSource):
    """A page source that requires (field_name, field_value) tuple items."""

    def __init__(
        self, entries: List[Tuple[str, str]], *, per_page=12, footer: bool = False
    ):
        super().__init__(entries, per_page=per_page)
        self.footer = footer
        self.embed = discord.Embed(colour=0x2F3136)

    async def format_page(self, menu: Pager, entries: Tuple[str, str]):
        self.embed.clear_fields()

        for key, value in entries:
            self.embed.add_field(name=key, value=value, inline=False)

        maximum = self.get_max_pages()
        if maximum > 1 and not self.footer:
            text = (
                f"Page {menu.current_page + 1}/{maximum} ({len(self.entries)} entries)"
            )
            self.embed.set_footer(text=text)

        return self.embed


class UrbanPageSource(menus.ListPageSource):
    """A page source that requires Dict[Any, Any] tuple items."""

    BRACKETED = re.compile(r"(\[(.+?)\])")

    def __init__(
        self, entries: List[Dict[Any, Any]], *, per_page=12, footer: bool = False
    ):
        super().__init__(entries, per_page=per_page)
        self.footer = footer
        self.embed = discord.Embed(colour=0x2F3136)

    # credit to Danny for this https://github.com/Rapptz/RoboDanny/blob/rewrite/cogs/buttons.py#L50-L58
    def cleanup_definition(self, definition: str, *, regex=BRACKETED) -> str:
        def repl(m):
            word = m.group(2)
            return f'[{word}](http://{word.replace(" ", "-")}.urbanup.com)'

        ret = regex.sub(repl, definition)
        if len(ret) >= 2048:
            return ret[0:2000] + " [...]"
        return ret

    async def format_page(self, menu: Pager, entries: Dict[Any, Any]):
        data = entries[0]
        embed = self.embed
        embed.clear_fields()
        maximum = self.get_max_pages()

        embed.title = data["word"]
        embed.description = self.cleanup_definition(data["definition"])
        embed.timestamp = parse(data["written_on"])

        embed.set_footer(
            text=f"Page {menu.current_page + 1}/{maximum} \nUploaded by {data['author']}"
        )

        return embed


class AvatarsPageSource(menus.ListPageSource):
    def __init__(self, entries: List[HistoryImage], *, per_page=1):
        super().__init__(entries, per_page=per_page)
        self.embed = discord.Embed(colour=0x2F3136)

    async def format_page(self, menu: Pager, entry: HistoryImage):
        maximum = self.get_max_pages()

        self.embed.set_footer(
            text=f"Page {menu.current_page + 1}/{maximum} (ID: {entry.id}) \nChanged"
        )
        self.embed.timestamp = entry.created_at
        self.embed.set_image(url=entry.url)

        return self.embed


class ImagePageSource(menus.ListPageSource):
    def __init__(self, entries, *, per_page=1):
        super().__init__(entries, per_page=per_page)
        self.embed = discord.Embed(colour=0x2F3136)

    async def format_page(self, menu: Pager, entries):
        self.embed.clear_fields()
        self.embed.set_image(url=entries)

        maximum = self.get_max_pages()

        if maximum > 1:
            text = (
                f"Page {menu.current_page + 1}/{maximum} ({len(self.entries)} entries)"
            )
            self.embed.set_footer(text=text)

        return self.embed


class SimplePageSource(menus.ListPageSource):
    async def format_page(self, menu, entries):
        pages = []
        for index, entry in enumerate(entries, start=menu.current_page * self.per_page):
            pages.append(f"{index + 1}. {entry}")

        maximum = self.get_max_pages()
        if maximum > 1:
            footer = (
                f"Page {menu.current_page + 1}/{maximum} ({len(self.entries)} entries)"
            )
            menu.embed.set_footer(text=footer)

        menu.embed.description = "\n".join(pages)
        return menu.embed


class SimplePages(Pager):
    """A simple pagination session reminiscent of the old Pages interface.

    Basically an embed with some normal formatting.
    """

    def __init__(self, entries, *, ctx: Context, per_page: int = 12):
        super().__init__(SimplePageSource(entries, per_page=per_page), ctx=ctx)
        self.embed = discord.Embed(colour=discord.Colour.blurple())
