"""Bot-lifetime admission and draining for user-initiated work."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import (
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
    nullcontext,
)
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from discord.ext import commands


class Draining(commands.CommandError):
    def __init__(self) -> None:
        super().__init__("Fishie is preparing to restart. Try again in a moment.")


@dataclass(eq=False, slots=True)
class _Request:
    kind: str
    users: int = 0


class Operations:
    """Track one logical request across nested calls and asyncio child tasks.

    All admission and bookkeeping happen synchronously on the bot event loop.
    A child inherits its request, but cannot reuse an expired admission after
    the last scope exits (e.g. a timer created during a previous command).
    """

    def __init__(self) -> None:
        self.draining = False
        self.pin: Callable[[], AbstractContextManager[Any]] = nullcontext
        self._active: set[_Request] = set()
        self._current: ContextVar[_Request | None] = ContextVar(
            "fishie_request", default=None
        )
        self._idle = asyncio.Event()
        self._idle.set()

    @property
    def accepting(self) -> bool:
        return not self.draining or self._current.get() in self._active

    @property
    def active_count(self) -> int:
        return len(self._active)

    def counts(self) -> dict[str, int]:
        return dict(Counter(request.kind for request in self._active))

    async def wait_idle(self) -> None:
        """Call after closing admission, outside any tracked request."""
        while self._active:
            await self._idle.wait()

    @contextmanager
    def track(self, kind: str) -> Iterator[None]:
        request = self._current.get()
        root = request is None or request not in self._active
        if root:
            if self.draining:
                raise Draining()
            request = _Request(kind)
        assert request is not None
        # A download used to fetch input for an effect or an upload is still
        # part of that same request, not another independent operation.
        if request.kind == "commands":
            request.kind = kind
        with self.pin() if root else nullcontext():
            token = self._current.set(request)
            self._active.add(request)
            self._idle.clear()
            request.users += 1
            try:
                yield
            finally:
                self._current.reset(token)
                request.users -= 1
                if not request.users:
                    self._active.remove(request)
                    if not self._active:
                        self._idle.set()

    @asynccontextmanager
    async def media(self, semaphore: asyncio.Semaphore) -> AsyncIterator[None]:
        """Include requests waiting for a worker slot, not just active renders."""
        with self.track("media"):
            async with semaphore:
                yield
