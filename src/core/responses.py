"""Short-lived ownership of replies to a single Discord message."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import discord
from cachetools import TTLCache
from discord.ext import commands

from .cog import command_paths, invoked_command

# Only exclude operations that would perform an action twice or leave a
# separate live session behind. Resolve aliases before checking either end
# of an edit. Child lookups (e.g. "race stats") are independent commands.
_LIBRARY_CHANGES = "alias block unblock hide unhide upload delete"
_WISH_CHANGES = (
    "wish wishseries wishbundle wishkakera scrapeseries unwish clearwish "
    "unwishseries clearwishseries unwishkakera"
)
_NO_EDIT = frozenset(
    """
    give description daily weekly work bid friend unfriend follow unfollow
    propose divorce pet phone hangup love unlove scrobble steal upload
    dehoist disable enable lock unlock ban softban mute unmute selfmute kick unban
    remind wordbomb lastletter blackjack slots luckyroll race mines crash
    2048 lightsout higher-or-lower heads-or-tails wordle memory rock-paper-scissors
    tictactoe connect4 color unscramble pokepractice wisherieska
    play pause restart repeat skip stop disconnect volume queue
    reply message banip botstatus shutdown reload
    """.split()
).union(
    _WISH_CHANGES.split(),
    {
        f"{parent} {child}"
        for parent, children in {
            "letterboxd": "import update",
            "films": "update",
            "timezone": "set clear",
            "remind": "delete clear",
            "giveaway": "create start edit end cancel reroll settings templates drop enter leave claim",
            "birthday": "set clear",
            "badges": "order",
            "profile badges": "order",
            "profile": "description",
            "anilist": "settings",
            "wordle": "settings",
            "friend-requests": "enable disable",
            "post": _LIBRARY_CHANGES + " repair",
            "video": _LIBRARY_CHANGES,
            "pokemon": "update add practice",
            "emoji": "create delete rename",
            "twitch": "follow mention unfollow",
            "snipe": "enable disable",
            "editsnipe": "enable disable",
            "highlight": "add remove import",
            "notify": "twitch anime",
            "mudae": _WISH_CHANGES + " wishserieska",
            "honeypot": "add edit move remove",
            "logger": "set avatar member activity vc channel role server moderation message clear",
            "voicemaster": "setup reset role lock unlock ghost unghost music name status limit bitrate permit reject claim transfer menu",
            "music": "queue preset play restart skip stop disconnect volume mixer pitch speed tone effect playlists search",
            "music queue": "empty remove move pause resume fastforward rewind repeat shuffle",
            "queue": "add",
            "tag": "create alias delete rename purge remove_id transfer claim edit",
            "pet": "walk feed cuddle ask hide show leave emoji award deduct redeem",
            "game": (
                "tic-tac-toe connect-four race luckyroll slots unscramble color-memorize "
                "2048 lights-out mines blackjack crash higher-or-lower heads-or-tails "
                "wordle wordbomb last-letter memory rock-paper-scissors"
            ),
        }.items()
        for child in children.split()
    },
)

# These whole command branches manage state, including nested subcommands.
_NO_EDIT_BRANCHES = frozenset(
    """
    dev jishaku badge settings tracking tracking-delete accounts prefix
    hourly-posts auto-download auto-solve auto-reactions starboard clownboard
    pinboard custom-role protection mass purge purchase equip unequip sell
    """.split()
).union(
    {
        "server edit",
        "profile equip",
        "profile unequip",
        "pet reward",
        "mudae toggle",
        "mudae copy",
        "notify add",
        "notify remove",
        "notify mention",
        "notify channel",
        "music jam",
    }
)


def repeatable(ctx: commands.Context) -> bool:
    target = invoked_command(ctx)
    if target is None or target.extras.get("lifecycle") or target.extras.get("no_edit"):
        return False
    if target.qualified_name in _NO_EDIT or target.extras.get("control") in _NO_EDIT:
        return False
    return not any(path in _NO_EDIT_BRANCHES for path in command_paths(target))


@dataclass
class Reply:
    message: discord.PartialMessage
    view: discord.ui.View | discord.ui.LayoutView | None
    version: int
    timer: asyncio.Task | None = None

    def retire(self, replacement: Reply | None = None) -> None:
        if self.timer and self.timer is not asyncio.current_task():
            self.timer.cancel()
        if self.view is not None and (
            not replacement or self.view is not replacement.view
        ):
            self.view.stop()

    async def delete(self) -> None:
        try:
            await self.message.delete()
        except discord.HTTPException:
            pass  # Already gone, or the channel/token is no longer available.


@dataclass
class Responses:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    delivered: asyncio.Event = field(default_factory=asyncio.Event)
    primary: Reply | None = None
    extras: list[Reply] = field(default_factory=list)
    version: int = 0
    deleted: bool = False
    author_id: int | None = None
    content_hash: int | None = None
    edited_at: datetime | None = None
    editable: bool = False
    edit_handler: str | None = None
    edit_target: int | None = None

    def ensure_current(self, version: int) -> None:
        if self.deleted or self.version != version:
            raise asyncio.CancelledError("Command response superseded")

    async def expire(self, reply: Reply, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self.lock:
            if self.primary is reply:
                self.primary = None
            elif reply in self.extras:
                self.extras.remove(reply)
            else:
                return
            reply.retire()
            await reply.delete()

    async def clear(self) -> None:
        self.delivered.set()
        async with self.lock:
            replies = self.extras
            if self.primary:
                replies.append(self.primary)
            self.primary = None
            self.extras = []
            # stop() cancels discord.py's timeout. A live wager still needs
            # its normal expiry policy when its source message disappears.
            expiring = [
                reply.view
                for reply in replies
                if reply.view is not None
                and not reply.view.is_finished()
                and getattr(reply.view, "expire_on_delete", False)
            ]
            for reply in replies:
                reply.retire()
        for view in expiring:
            try:
                await view.on_timeout()
            except Exception:
                logging.getLogger(__name__).exception("Failed to expire a deleted game")
        for reply in replies:
            await reply.delete()


class ResponseRegistry:
    def __init__(self) -> None:
        # A fixed window from invocation, independent of Discord's message
        # cache. Progress updates and edits never extend it.
        self.sources = TTLCache[tuple[int, int], Responses](1000, 300)

    def bind(self, ctx: Any) -> Responses:
        if ctx._responses is None:
            if ctx.interaction is not None:
                # Interactions may share a target message, not a reply.
                ctx._responses = Responses()
            else:
                key = (ctx.channel.id, ctx.message.id)
                ctx._responses = self.sources.setdefault(key, Responses())
        return ctx._responses

    def begin(self, ctx: Any) -> None:
        state = self.bind(ctx)
        if ctx.interaction is None and state.author_id is None:
            state.author_id = ctx.author.id
            state.content_hash = hash(ctx.message.content)
            state.edited_at = ctx.message.edited_at
            state.editable = repeatable(ctx)

    async def edit(self, bot: Any, event: discord.RawMessageUpdateEvent) -> None:
        if not {"content", "author"} <= event.data.keys():
            return
        message = event.message
        if message.author.bot or message.webhook_id or not message.edited_at:
            return
        key = (event.channel_id, event.message_id)
        state = self.sources.get(key)
        if state is None:
            # Only a persisted, pending reminder can outlive the edit window.
            tools = getattr(bot, "tools", None)
            if not tools or not (
                restored := await tools.restore_reminder_edit(message)
            ):
                return
            state = self.sources.setdefault(key, restored)
        if (
            not state.editable
            or state.deleted
            or message.author.id != state.author_id
            or (state.edited_at and message.edited_at <= state.edited_at)
        ):
            return
        state.edited_at = message.edited_at
        digest = hash(message.content)
        if digest == state.content_hash:
            return
        state.content_hash = digest
        # A correction can arrive during an online lookup. Let the initial
        # invocation establish the reply ID before superseding its output.
        if not state.primary and not state.edit_target:
            try:
                await asyncio.wait_for(state.delivered.wait(), timeout=90)
            except TimeoutError:
                return
            if not state.primary:
                return
        ctx = await bot.get_context(message)
        if state.deleted or not state.editable or state.content_hash != digest:
            return
        ctx._responses = state
        if state.edit_handler:
            command = bot.get_command(state.edit_handler)
            prepare = getattr(
                getattr(command, "cog", None), "prepare_command_edit", None
            )
            if not prepare or not prepare(ctx):
                return
        elif not repeatable(ctx):
            return
        state.version += 1
        ctx._response_version = state.version
        await bot.invoke(ctx)  # Keep the normal checks, cooldowns and drain gate.

    async def remove(self, channel_id: int, ids: set[int]) -> None:
        pending = []
        for message_id in ids:
            state = self.sources.get((channel_id, message_id))
            if state and not state.deleted:
                state.deleted = True
                pending.append(state)
        # Invalidate the whole batch before yielding to the first HTTP call.
        for state in pending:
            await state.clear()
