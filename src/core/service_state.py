"""Keep scheduled work, deliveries and active sessions independent of deployments."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from functools import wraps
from types import MethodType
from typing import TYPE_CHECKING, Any

import discord
from discord.ext import commands, tasks

if TYPE_CHECKING:
    from .bot import Fishie


class ServiceState:
    """Track *executing* callbacks; sleeping loops and future timers never block."""

    def __init__(self, bot: Fishie) -> None:
        self.bot = bot
        self._active: dict[asyncio.Task[Any], str] = {}
        self._idle = asyncio.Event()
        self._idle.set()
        self._resume = asyncio.Event()
        self._resume.set()
        self.draining = False

    def _handler(
        self,
        callback: Callable[..., Awaitable[Any]],
        kind: str | None,
        *,
        pin: Callable[[], AbstractContextManager[None]] | None = None,
    ) -> Callable[..., Awaitable[Any]]:
        # A listener can call another listener, or a scheduler can run a
        # webhook claim. Keep the entire chain on a single implementation.
        @wraps(callback)
        async def run(*args: Any, **kwargs: Any) -> Any:
            task = asyncio.current_task()
            if task is None or task in self._active:
                return await callback(*args, **kwargs)
            if kind in {"scheduled", "deliveries"}:
                await self._resume.wait()
            if kind:
                self._active[task] = kind
                self._idle.clear()
            try:
                manager = getattr(self.bot, "reload_manager", None)
                with (pin or getattr(manager, "pin", nullcontext))():
                    return await callback(*args, **kwargs)
            finally:
                if kind:
                    del self._active[task]
                    if not self._active:
                        self._idle.set()

        return run

    def bind_view(
        self, view: discord.ui.View | discord.ui.LayoutView, command: Any
    ) -> None:
        """Keep temporary controls on the version that rendered their message."""
        if (
            not view.timeout
            or not view.is_dispatchable()
            or view.is_finished()
            or getattr(view, "_fishie_controls", False)
        ):
            return
        from .bot import command_requires_tracking_consent

        # Authorization always runs against live state. For history, consent
        # and privacy controls keep the entire callback on current code too.
        root = getattr(command, "root_parent", None) or command
        live = (
            getattr(view, "privacy_subjects", ())
            or command_requires_tracking_consent(command)
            or getattr(root, "name", "") in {"settings", "tracking", "reactions"}
        )
        manager = self.bot.reload_manager
        captured = None if live else manager.router.capture()

        def version() -> AbstractContextManager[None]:
            return (captured or manager.pin)()

        def bind_controls() -> None:
            for item in view.walk_children():
                if not item.is_dispatchable():
                    continue
                callback = item.callback
                if getattr(callback, "_fishie_view", None) == view.id:
                    continue
                wrapped = self._handler(callback, "interactions", pin=version)
                setattr(wrapped, "_fishie_view", view.id)
                setattr(item, "callback", wrapped)

        check = view.interaction_check
        stop = view.stop
        timeout = view.on_timeout

        @wraps(check)
        async def authorize(interaction: discord.Interaction) -> bool:
            if not self._resume.is_set():
                await interaction.response.send_message(
                    "Fishie is restarting. Try again shortly.", ephemeral=True
                )
                return False
            if not await check(interaction):
                return False
            # A layout paginator may replace all buttons on each edit.
            bind_controls()
            return True

        @wraps(stop)
        def release() -> None:
            nonlocal captured
            captured = None
            stop()

        @wraps(timeout)
        async def expire() -> None:
            nonlocal captured
            try:
                await timeout()
            finally:
                captured = None

        bind_controls()
        setattr(view, "interaction_check", self._handler(authorize, "interactions"))
        setattr(view, "on_timeout", self._handler(expire, "interactions", pin=version))
        setattr(view, "stop", release)
        setattr(view, "_fishie_controls", True)

    def _bind_method(self, obj: Any, name: str, kind: str | None) -> None:
        method = getattr(obj, name)
        if isinstance(method, MethodType):
            wrapped = MethodType(self._handler(method.__func__, kind), method.__self__)
            setattr(obj, name, wrapped)
        else:
            setattr(obj, name, self._handler(method, kind))

    def bind(self, cog: commands.Cog) -> None:
        """Bind once, before discord.py starts tasks and registers listeners."""
        if getattr(cog, "_fishie_services", None) is self:
            return
        # Loop.__get__ makes a per-cog copy. Never modify the shared descriptor
        # or replace a running Loop: its schedule and task must survive reloads.
        loops = {
            name
            for base in type(cog).__mro__
            for name, value in vars(base).items()
            if isinstance(value, tasks.Loop)
        }
        for name in loops:
            loop = getattr(cog, name)
            if isinstance(loop, tasks.Loop):
                loop.coro = self._handler(loop.coro, "scheduled")
        for name in {method for _, method in cog.__cog_listeners__}:
            # The media operations registry already tracks both auto routes.
            kind = None if name in {"auto_download", "auto_upload"} else "tracking"
            self._bind_method(cog, name, kind)

        # Reminder claims and Twitch webhooks may start outside a Loop. The
        # claim and the hand-off to a delivery task must not be interrupted.
        if cog.qualified_name == "Tools":
            self._bind_method(cog, "call_timer", "deliveries")
            # Children outlive the dispatching task. Pin their own version;
            # _pending_tasks already accounts for them until completion.
            self._bind_method(cog, "_finish_delivery", None)
            self._bind_method(cog, "_send_highlight_notification", None)
            self._bind_method(cog, "_repair_uncredited_bonus_events", None)
        elif cog.qualified_name == "Events":
            self._bind_method(cog, "process_twitch_event_message", "deliveries")
        elif cog.qualified_name == "Currency":
            self._bind_method(cog, "_finish_work_task", "settlements")
        elif cog.qualified_name == "Fun":
            # Finishing a game generally removes it from the playable registry
            # *before* settling its wagers. Wait through that transaction too.
            for name in dir(cog):
                if name.startswith(("_finish_", "_settle_")) or name in {
                    "_start_blackjack_duel",
                    "_start_pvp_choice_game",
                    "_submit_wordle_guess",
                    "_wordle_interaction_give_up",
                    "_close_phone",
                    "_record_click",
                }:
                    self._bind_method(cog, name, "settlements")
            for attr in ("_connectfour_controller", "_tictactoe_controller"):
                controller = getattr(cog, attr)
                for name in (
                    "start_bot_game",
                    "start_user_game",
                    "restart_game",
                    "record_game",
                ):
                    self._bind_method(controller, name, "settlements")
        setattr(cog, "_fishie_services", self)

    def set_draining(self, enabled: bool) -> None:
        # A song or game might last hours. Keep schedulers, tracking and
        # reminders running until the actual shutdown hand-off.
        self.draining = enabled
        if not enabled:
            self._resume.set()

    def _pending_tasks(self) -> dict[asyncio.Task[Any], str]:
        tools = self.bot.get_cog("Tools")
        pending = {
            task: kind
            for attr, kind in (
                ("_deliveries", "deliveries"),
                ("_highlight_tasks", "highlights"),
            )
            for task in getattr(tools, attr, ())
            if not task.done()
        }
        repair = getattr(tools, "_reputation_repair_task", None)
        if repair is not None and not repair.done():
            pending[repair] = "scheduled"
        return pending

    def counts(self) -> dict[str, int]:
        """Only live work, never passive views or a user's open voice history."""
        counts = Counter(self._active.values())
        counts.update(self._pending_tasks().values())
        fun = self.bot.get_cog("Fun")
        if fun is not None:
            counts["games"] = getattr(fun, "active_game_count")()
            counts["phone"] = len(
                {id(c) for c in getattr(fun, "_phone_connections").values()}
            )
            counts["phone"] += len(getattr(fun, "_phone_ringers"))
        currency = self.bot.get_cog("Currency")
        counts["work"] = len(getattr(currency, "_work_sessions", ()))
        return dict(+counts)

    async def prepare_restart(self) -> None:
        """Pause new timer claims and settle work already admitted before closing."""
        self._resume.clear()
        try:
            # A claim can finish by spawning a delivery. Never wait on the
            # long-lived dispatcher itself, nor cancel a delivery on timeout.
            while True:
                await self._idle.wait()
                pending = self._pending_tasks()
                if not pending:
                    break
                await asyncio.wait(pending.keys())
            fun = self.bot.get_cog("Fun")
            if fun is not None:
                await getattr(fun, "flush_click_cache")()
                # The normal periodic flush requeues failed writes for retry.
                # A restart must not discard that retry queue.
                if getattr(fun, "_click_pending_total") or getattr(
                    fun, "_click_pending_rewards"
                ):
                    raise RuntimeError("Click rewards or counters are still pending.")
            await self._idle.wait()
            if self.counts():
                raise RuntimeError(
                    "A service became active during shutdown. Retry once it finishes."
                )
        except BaseException:
            self._resume.set()
            raise
