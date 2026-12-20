from __future__ import annotations

import inspect
from copy import deepcopy
from io import StringIO
from typing import TYPE_CHECKING, Any, Callable, Dict, Generic, Optional, TypeVar

import aiohttp
import discord
from discord.context_managers import Typing
from discord.ext import commands
from discord.ext.commands.context import DeferTyping

if TYPE_CHECKING:
    from core import Fishie

T = TypeVar("T")

VALID_EDIT_KWARGS: Dict[str, Any] = {
    "content": None,
    "embeds": [],
    "attachments": [],
    "suppress": False,
    "delete_after": None,
    "allowed_mentions": None,
    "view": None,
}


def _color_value(value: object) -> int | None:
    """Return a Discord colour as an integer without coercing ``None``."""

    if isinstance(value, discord.Colour):
        return value.value
    if isinstance(value, int):
        return value
    if isinstance(value, dict):
        return _color_value(value.get("hex_value") or value.get("value"))
    if isinstance(value, str):
        text = value.strip().casefold()
        if text.startswith("#"):
            text = text[1:]
        elif text.startswith("0x"):
            text = text[2:]
        if len(text) != 6:
            return None
        try:
            parsed = int(text, 16)
        except ValueError:
            return None
        return parsed if 0 <= parsed <= 0xFFFFFF else None
    return None


def _replace_default_container_colors(
    item: object,
    *,
    default_color: int,
    user_color: discord.Colour,
) -> None:
    """Apply a user's colour to Components V2 containers using Fishie's default.

    This intentionally leaves explicit semantic colours (red errors, green
    success states, role colours, and so on) untouched.  Views are traversed
    recursively because Sections and Containers can nest their children.
    """

    sentinel = object()
    current = getattr(item, "accent_color", sentinel)
    if current is not sentinel and (
        current is None or _color_value(current) == default_color
    ):
        try:
            setattr(item, "accent_color", user_color)
        except (AttributeError, TypeError):
            pass

    children = getattr(item, "children", None)
    if not isinstance(children, (list, tuple)):
        return
    for child in children:
        _replace_default_container_colors(
            child,
            default_color=default_color,
            user_color=user_color,
        )


class ConfirmationView(discord.ui.View):
    def __init__(
        self,
        *,
        timeout: float,
        author_id: int,
        ctx: Context,
        delete_after: bool,
        confirm_label: str = "Confirm",
        cancel_label: str = "Cancel",
    ) -> None:
        super().__init__(timeout=timeout)
        self.confirm.label = confirm_label
        self.cancel.label = cancel_label
        self.value: Optional[bool] = None
        self.delete_after: bool = delete_after
        self.author_id: int = author_id
        self.ctx: Context = ctx
        self.message: Optional[discord.Message] = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and interaction.user.id == self.author_id:
            return True

        await interaction.response.send_message(
            "This confirmation dialog is not for you.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        if self.delete_after and self.message:
            try:
                await self.message.delete()
            except discord.HTTPException:
                pass

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.green)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.value = True
        await interaction.response.defer()
        if self.delete_after:
            await interaction.delete_original_response()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        await interaction.response.defer()
        if self.delete_after:
            await interaction.delete_original_response()
        self.stop()


class DisambiguatorView(discord.ui.View, Generic[T]):
    message: Optional[discord.Message]
    selected: Optional[T]

    def __init__(self, ctx: Context, data: list[T], entry: Callable[[T], Any]):
        super().__init__()
        self.ctx: Context = ctx
        self.data: list[T] = data
        self.message = None
        self.selected = None

        options = []
        for i, x in enumerate(data):
            opt = entry(x)
            if not isinstance(opt, discord.SelectOption):
                opt = discord.SelectOption(label=str(opt))
            opt.value = str(i)
            options.append(opt)

        select = discord.ui.Select(options=options)

        select.callback = self.on_select_submit
        self.select = select
        self.add_item(select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user and interaction.user.id == self.ctx.author.id:
            return True

        await interaction.response.send_message(
            "This selection menu is not for you.", ephemeral=True
        )
        return False

    async def on_timeout(self) -> None:
        if not self.message:
            return

        try:
            if self.message.flags.ephemeral:
                await self.message.edit(view=None)
            else:
                await self.message.delete()
                self.ctx._previous_message = None
        except discord.HTTPException:
            pass

    async def on_select_submit(self, interaction: discord.Interaction):
        index = int(self.select.values[0])
        self.selected = self.data[index]
        await interaction.response.defer()
        message = self.message
        if message is not None and not message.flags.ephemeral:
            await message.delete()
            self.ctx._previous_message = None

        self.stop()


class Context(commands.Context["Fishie"]):
    session: aiohttp.ClientSession
    bot: "Fishie"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.session = self.bot.session
        self._message_count: int = 0
        self.pool = self.bot.pool

    @property
    def embed_color(self) -> discord.Colour:
        """Return this author's equipped profile colour when available.

        The colour cache is deliberately optional so command contexts created
        by tests, migrations, or an older process continue to use Fishie's
        standard accent colour until the bot's colour cache is ready.
        """

        fallback = _color_value(getattr(self.bot, "embedcolor", None))
        if fallback is None:
            fallback = discord.Colour.blurple().value

        user_id = getattr(getattr(self, "author", None), "id", None)
        getter = getattr(self.bot, "get_user_color", None)
        if user_id is None or not callable(getter):
            return discord.Colour(fallback)
        try:
            value = getter(int(user_id))
        except Exception:
            return discord.Colour(fallback)
        # The cache API is synchronous by design.  Avoid leaking an un-awaited
        # coroutine if an older deployment still exposes an async method.
        if inspect.isawaitable(value):
            close = getattr(value, "close", None)
            if callable(close):
                close()
            return discord.Colour(fallback)
        resolved = _color_value(value)
        try:
            return discord.Colour(fallback if resolved is None else resolved)
        except (TypeError, ValueError):
            return discord.Colour(fallback)

    @property
    def embedcolor(self) -> int:
        """Integer form of :attr:`embed_color` for legacy command code."""

        return self.embed_color.value

    def _prepare_response(self, kwargs: Dict[str, Any]) -> None:
        """Bind temporary controls and apply the user's default embed colour.

        Explicit colours are preserved.  This makes the hook safe for the
        many commands that use red/orange/green colours to communicate state.
        """

        view = kwargs.get("view")
        services = getattr(self.bot, "service_state", None)
        if services is not None and isinstance(
            view, (discord.ui.View, discord.ui.LayoutView)
        ):
            services.bind_view(view, self.command)

        default = _color_value(getattr(self.bot, "embedcolor", None))
        if default is None:
            return
        user_color = self.embed_color

        embeds: list[object] = []
        embed = kwargs.get("embed")
        if embed is not None:
            embeds.append(embed)
        many_embeds = kwargs.get("embeds")
        if isinstance(many_embeds, (list, tuple)):
            embeds.extend(many_embeds)
        for embed in embeds:
            if not isinstance(embed, discord.Embed):
                continue
            if embed.colour is None or _color_value(embed.colour) == default:
                embed.colour = user_color

        if view is not None:
            _replace_default_container_colors(
                view,
                default_color=default,
                user_color=user_color,
            )

    async def prompt(
        self,
        message: str,
        *,
        timeout: float = 60.0,
        delete_after: bool = True,
        author_id: Optional[int] = None,
        confirm_label: str = "Confirm",
        cancel_label: str = "Cancel",
        **kwargs,
    ) -> Optional[discord.Message]:
        author_id = self.author.id if author_id is None else author_id
        view = ConfirmationView(
            timeout=timeout,
            delete_after=delete_after,
            ctx=self,
            author_id=author_id,
            confirm_label=confirm_label,
            cancel_label=cancel_label,
        )
        view.message = await self.send(message, view=view, **kwargs)
        await view.wait()
        if view.value:
            if delete_after:
                self._previous_message = None
            return view.message
        else:
            try:
                await view.message.delete()
            except discord.HTTPException:
                pass
            self._previous_message = None

            return None

    async def disambiguate(
        self, matches: list[T], entry: Callable[[T], Any], *, ephemeral: bool = False
    ) -> T:
        if len(matches) == 0:
            raise ValueError("No results found.")

        if len(matches) == 1:
            return matches[0]

        if len(matches) > 25:
            raise ValueError("Too many results... sorry.")

        view = DisambiguatorView(self, matches, entry)
        view.message = await self.send(
            "There are too many matches... Which one did you mean?",
            view=view,
            ephemeral=ephemeral,
        )
        await view.wait()
        if view.selected is None:
            raise commands.BadArgument("Selection timed out.")
        return view.selected

    async def trigger_typing(
        self, *, ephemeral: bool = False
    ) -> Typing | DeferTyping | None:
        try:
            return super().typing(ephemeral=ephemeral)
        except (AttributeError, RuntimeError, TypeError):
            return

    @property
    def get_prefix(self):
        prefix = self.prefix
        if (
            prefix
            and not prefix.endswith(" ")
            and self.message.content.startswith(f"{prefix} ")
        ):
            return f"{prefix} "

        return prefix

    def too_big(self, text: str) -> discord.File:
        s = StringIO()
        s.write(text)
        s.seek(0)
        file = discord.File(s, "large.txt")  # type: ignore
        return file

    @property
    def ref(self) -> Optional[discord.Message]:
        ref = self.message.reference

        if not ref:
            return None

        if isinstance(ref.resolved, discord.DeletedReferencedMessage):
            return None

        return ref.resolved

    # thanks leo
    async def send(
        self, content: str | None = None, *args: Any, **kwargs: Any
    ) -> discord.Message:
        if kwargs.get("embed") and kwargs.get("embeds"):
            raise TypeError("Cannot mix embed and embeds keyword arguments.")

        embeds = kwargs.pop("embeds", []) or (
            [kwargs.pop("embed")] if kwargs.get("embed", None) else []
        )

        kwargs["embeds"] = embeds
        self._prepare_response(kwargs)

        if self._previous_message:
            new_kwargs = deepcopy(VALID_EDIT_KWARGS)
            new_kwargs["content"] = content
            new_kwargs.update(kwargs)
            edit_kw = {k: v for k, v in new_kwargs.items() if k in VALID_EDIT_KWARGS}
            attachments = new_kwargs.pop("files", []) or (
                [new_kwargs.pop("file")] if new_kwargs.get("file", None) else []
            )

            if attachments:
                edit_kw["attachments"] = attachments
                new_kwargs["files"] = attachments

            try:
                m = await self._previous_message.edit(**edit_kw)
                self._previous_message = m
                self._message_count += 1
                return m
            except discord.HTTPException:
                self._previous_message = None
                self._previous_message = m = await super().send(content, **kwargs)
                self._message_count += 1
                return m

        self._previous_message = m = await super().send(content, **kwargs)
        self._message_count += 1
        return m

    async def send_new(
        self, content: str | None = None, **kwargs: Any
    ) -> discord.Message:
        """Send a separate response without replacing the cached response."""
        self._prepare_response(kwargs)
        return await super().send(content, **kwargs)

    @property
    def _previous_message(self) -> Optional[discord.Message]:
        if self.message or self.interaction:
            try:
                return self.bot.messages[self._message_cache_key]
            except KeyError:
                return None

    @_previous_message.setter
    def _previous_message(self, message: Optional[discord.Message]) -> None:
        if isinstance(message, discord.Message):
            self.bot.messages[self._message_cache_key] = message
        else:
            self.bot.messages.pop(self._message_cache_key, None)

    @property
    def _message_cache_key(self) -> str:
        """Return a stable key for responses belonging to this context."""
        if self.message:
            return (
                "<extensions.context bound to message "
                f"({self.channel.id}-{self.message.id}-0)>"
            )
        if self.interaction:
            return f"<extensions.context bound to interaction {self.interaction.id}>"
        return repr(self)

    def __repr__(self) -> str:
        if self.message:
            return f"<extensions.context bound to message ({self.channel.id}-{self.message.id}-{self._message_count})>"
        elif self.interaction:
            return f"<extensions.context bound to interaction {self.interaction}>"

        return super().__repr__()


class GuildContext(Context):
    author: discord.Member
    channel: discord.abc.GuildChannel
    guild: discord.Guild


async def setup(bot: "Fishie") -> None:
    bot.context_cls = Context


async def teardown(bot: Fishie) -> None:
    bot.context_cls = commands.Context
