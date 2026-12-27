from __future__ import annotations

import asyncio
import time
from contextlib import ExitStack
from io import StringIO
from typing import TYPE_CHECKING, Any, Callable, Dict, Generic, Optional, TypeVar

import aiohttp
import discord
from discord.ext import commands

from core.responses import Reply, Responses

if TYPE_CHECKING:
    from core import Fishie

T = TypeVar("T")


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
        current is None or getattr(current, "value", current) == default_color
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

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.green)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        self.value = True
        await interaction.response.defer()
        self.stop()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.red)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.value = False
        await interaction.response.defer()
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

    async def wait(self) -> bool:
        timed_out = await super().wait()
        if self.message is not None:
            await self.ctx._finish_prompt(self, delete=not self.message.flags.ephemeral)
        return timed_out

    async def on_select_submit(self, interaction: discord.Interaction):
        index = int(self.select.values[0])
        self.selected = self.data[index]
        await interaction.response.defer()
        self.stop()


class Context(commands.Context["Fishie"]):
    session: aiohttp.ClientSession
    bot: "Fishie"

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.invoked_at = time.monotonic()
        self.session = self.bot.session
        self._responses: Responses | None = None
        self._response_version = 0
        self._private_response = False
        self._message_count: int = 0
        self.pool = self.bot.pool

    @property
    def embed_color(self) -> discord.Colour:
        fallback = getattr(self.bot, "embedcolor", None)
        if fallback is None:
            fallback = discord.Colour.blurple().value
        user_id = getattr(getattr(self, "author", None), "id", None)
        getter = getattr(self.bot, "get_user_color", None)
        value = getter(user_id) if user_id is not None and callable(getter) else None
        if isinstance(value, discord.Colour):
            return value
        return discord.Colour(value if isinstance(value, int) else fallback)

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

        default = self.bot.embedcolor
        user_color = self.embed_color

        embeds = kwargs.get("embeds")
        if isinstance(embeds, (list, tuple)):
            for embed in embeds:
                if isinstance(embed, discord.Embed) and (
                    embed.colour is None or embed.colour.value == default
                ):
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
        await self._finish_prompt(view, delete=delete_after or not view.value)
        return view.message if view.value else None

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
            "Which one did you mean?",
            view=view,
            ephemeral=ephemeral,
        )
        await view.wait()
        if view.selected is None:
            raise commands.BadArgument("Selection timed out.")
        return view.selected

    async def _finish_prompt(self, view: discord.ui.View, *, delete: bool) -> None:
        state = self.bot.responses.bind(self)
        async with state.lock:
            state.ensure_current(self._response_version)
            reply = state.primary
            if not reply or reply.view is not view:
                raise asyncio.CancelledError("Prompt replaced")
            if delete and not self.is_command_edit:
                state.primary = None
                reply.retire()
                await reply.delete()
            else:
                try:
                    reply.message = await reply.message.edit(view=None)
                    reply.view = None
                except discord.HTTPException:
                    pass
            state.ensure_current(self._response_version)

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

    @property
    def is_command_edit(self) -> bool:
        return self._response_version > 0

    @property
    def edit_target(self) -> int | None:
        return self._responses.edit_target if self._responses else None

    def allow_command_edits(
        self, enabled: bool = True, *, target: int | None = None
    ) -> None:
        """Opt into a cog's edit parser, optionally bound to one saved record."""
        state = self.bot.responses.bind(self)
        state.ensure_current(self._response_version)
        state.edit_handler = self.command.qualified_name if enabled else None
        state.edit_target = target if enabled else None
        state.editable = enabled

    async def send(self, content: str | None = None, **kwargs: Any) -> discord.Message:
        return await self._deliver(content, kwargs, separate=False)

    async def send_new(
        self, content: str | None = None, **kwargs: Any
    ) -> discord.Message:
        """Send an additional response owned by the same source message."""
        return await self._deliver(content, kwargs, separate=True)

    async def _send_fresh(self, content: str | None, kwargs: dict) -> discord.Message:
        interaction = self.interaction
        if interaction is None:
            return await super().send(content, **kwargs)

        # Context.send falls back to the public channel for an expired token,
        # even for ephemeral responses. Never change transports mid-request.
        if interaction.is_expired():
            raise discord.ClientException("Interaction expired")
        options = {
            k: v
            for k, v in kwargs.items()
            if v is not None
            and k
            in {
                "tts",
                "embed",
                "embeds",
                "file",
                "files",
                "allowed_mentions",
                "view",
                "suppress_embeds",
                "ephemeral",
                "silent",
                "poll",
            }
        }
        if not interaction.response.is_done():
            result = await interaction.response.send_message(content, **options)
            if isinstance(result.resource, discord.InteractionMessage):
                return result.resource
            return await interaction.original_response()
        if (
            options.get("ephemeral")
            and interaction.response.type
            is discord.InteractionResponseType.deferred_channel_message
            and not self._message_count
        ):
            # Discord inherits the public defer's visibility for the first
            # followup. Resolve that placeholder before sending private data.
            original = await interaction.original_response()
            if original.flags.loading and not original.flags.ephemeral:
                await interaction.delete_original_response()
        return await interaction.followup.send(content, wait=True, **options)

    @staticmethod
    async def _edit_reply(
        message: discord.PartialMessage,
        content: str | None,
        kwargs: dict,
        files: list[discord.File],
    ) -> discord.Message | None:
        options = {
            "content": content,
            "embeds": kwargs.get("embeds") or [],
            "allowed_mentions": kwargs.get("allowed_mentions"),
            "view": kwargs.get("view"),
        }
        if isinstance(message, discord.Message) and not isinstance(
            message, (discord.InteractionMessage, discord.WebhookMessage)
        ):
            options["suppress"] = kwargs.get("suppress_embeds", False)
        # discord.py closes even failed uploads. Borrow each stream for the
        # edit so a path-backed file can still be sent on Unknown Message.
        with ExitStack() as stack:
            borrowed = []
            for file in files:
                upload = discord.File(
                    file.fp,
                    file.filename,
                    description=file.description,
                    spoiler=file.spoiler,
                )
                stack.callback(upload.close)
                borrowed.append(upload)
            try:
                return await message.edit(attachments=borrowed, **options)
            except discord.NotFound as exc:
                if exc.code != 10008:
                    raise
        for file in files:
            file.reset()
        return None

    @staticmethod
    def _layout_edit(
        content: str | None, kwargs: dict, files: list[discord.File]
    ) -> None:
        """Discord can't turn a Components V2 message back into a classic one."""
        ui = discord.ui
        layout = ui.LayoutView(timeout=None)
        if content:
            layout.add_item(ui.TextDisplay(str(content)))
        images = []
        for embed in kwargs.pop("embeds", ()):
            lines = []
            if embed.author.name:
                lines.append(f"**{embed.author.name}**")
            if embed.title:
                lines.append(f"## {embed.title}")
            if embed.description:
                lines.append(embed.description)
            lines.extend(f"**{f.name}** {f.value}" for f in embed.fields)
            if embed.footer.text:
                lines.append(f"-# {embed.footer.text}")
            if lines:
                layout.add_item(ui.TextDisplay("\n".join(lines)))
            if embed.image.url or embed.thumbnail.url:
                images.append(embed.image.url or embed.thumbnail.url)
        for file in files:
            url = f"attachment://{file.filename}"
            if url in images:
                continue
            if file.filename.lower().endswith(
                (".png", ".jpg", ".jpeg", ".gif", ".webp", ".mp4", ".webm")
            ):
                images.append(url)
            else:
                layout.add_item(ui.File(url))
        for start in range(0, len(images), 10):
            layout.add_item(
                ui.MediaGallery(
                    *(
                        discord.MediaGalleryItem(url)
                        for url in images[start : start + 10]
                    )
                )
            )
        # Classic callbacks can only edit classic embeds. Keep link buttons,
        # but don't attach controls that would issue invalid follow-up edits.
        if view := kwargs.get("view"):
            links = [
                item
                for item in view.children
                if isinstance(item, ui.Button) and item.url
            ]
            for start in range(0, len(links), 5):
                layout.add_item(ui.ActionRow(*links[start : start + 5]))
        kwargs["view"] = layout
        kwargs.setdefault("allowed_mentions", discord.AllowedMentions.none())

    def _must_replace(self, old: Reply, kwargs: dict) -> bool:
        view = kwargs.get("view")
        return bool(
            (
                isinstance(old.message, discord.Message)
                and old.message.flags.components_v2
                and not (view and view.has_components_v2())
            )
            or (
                self.interaction is not None
                and kwargs.get("ephemeral")
                and not old.message.flags.ephemeral
            )
            or kwargs.get("poll")
            # Already-dispatched callbacks may edit their message directly.
            # Give a different set of interactive controls a different ID.
            or (
                old.view is not None
                and old.view is not view
                and old.view.is_dispatchable()
            )
        )

    async def _deliver(
        self, content: str | None, kwargs: dict, *, separate: bool
    ) -> discord.Message:
        if kwargs.get("embed") is not None and kwargs.get("embeds") is not None:
            raise TypeError("Cannot mix embed and embeds keyword arguments.")
        if kwargs.get("file") is not None and kwargs.get("files") is not None:
            raise TypeError("Cannot mix file and files keyword arguments.")
        if (embed := kwargs.pop("embed", None)) is not None:
            kwargs["embeds"] = [embed]
        files = kwargs.get("files") or ([kwargs["file"]] if kwargs.get("file") else [])
        delay = kwargs.pop("delete_after", None)
        state = self.bot.responses.bind(self)
        with ExitStack() as stack:
            for file in files:
                stack.callback(file.close)
            async with state.lock:
                version = self._response_version
                state.ensure_current(version)
                if self.interaction is not None and self.interaction.is_expired():
                    raise discord.ClientException("Interaction expired")
                if self.interaction is not None and self._private_response:
                    kwargs["ephemeral"] = True
                if self.is_command_edit:
                    # A command edit never creates a message, even if the
                    # original expired, was deleted, or the handler uses send_new.
                    separate = False
                    if not state.primary or kwargs.get("poll"):
                        raise asyncio.CancelledError("No editable response")
                    previous = state.primary.message
                    view = kwargs.get("view")
                    if (
                        isinstance(previous, discord.Message)
                        and previous.flags.components_v2
                        and not (view and view.has_components_v2())
                    ):
                        self._layout_edit(content, kwargs, files)
                        content = None
                self._prepare_response(kwargs)
                old = None if separate else state.primary
                message = None
                if old and (
                    self.is_command_edit or not self._must_replace(old, kwargs)
                ):
                    # Stop before discord.py registers the replacement under
                    # the same message ID, especially for reused custom IDs.
                    if old.view is not None and old.view is not kwargs.get("view"):
                        old.view.stop()
                        old.view = None
                    message = await self._edit_reply(
                        old.message, content, kwargs, files
                    )
                if message is None:
                    if self.is_command_edit:
                        raise asyncio.CancelledError("Original response was deleted")
                    state.ensure_current(version)
                    message = await self._send_fresh(content, kwargs)
                reply = Reply(message, kwargs.get("view"), version)
                if self.interaction is not None and message.flags.ephemeral:
                    self._private_response = True
                self._message_count += 1
                if separate:
                    state.extras.append(reply)
                else:
                    state.primary = reply
                    state.delivered.set()
                if delay is not None:
                    reply.timer = asyncio.create_task(state.expire(reply, delay))
                if old:
                    old.retire(reply)
                    if old.message.id != message.id:
                        await old.delete()
                for extra in state.extras.copy():
                    if extra.version != version:
                        state.extras.remove(extra)
                        extra.retire()
                        await extra.delete()
                state.ensure_current(version)
                return message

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
