"""Shared, unsigned Last.fm reads. Authenticated requests stay on the callback app."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from cachetools import TTLCache
from discord.ext import commands

_URL = "https://ws.audioscrobbler.com/2.0/"
_UNAVAILABLE = "Last.fm is unavailable right now. Please try again shortly."
_LIMITED = "Last.fm is rate limiting requests. Please try again shortly."
_CacheKey = tuple[tuple[str, str], ...]


def _retry_after(value: str | None) -> float:
    if value:
        if value.isascii() and value.isdigit() and len(value) < 12:
            return max(1, int(value))
        try:
            return max(1, parsedate_to_datetime(value).timestamp() - time.time())
        except (ValueError, TypeError, OverflowError, OSError):
            pass
    return 2.0


class LastFmReads:
    def __init__(self, session: aiohttp.ClientSession, *keys: str | None) -> None:
        self._session = session
        self._keys = deque(dict.fromkeys(k.strip() for k in keys if k and k.strip()))
        self._disabled_until: dict[str, float] = {}
        self._limited_until = 0.0
        self._starts: deque[float] = deque(maxlen=5)
        self._slots = asyncio.Semaphore(5)
        self._cache = TTLCache[_CacheKey, dict[str, Any]](maxsize=512, ttl=30)
        self._pending: dict[_CacheKey, asyncio.Task[dict[str, Any]]] = {}

    async def close(self) -> None:
        pending = list(self._pending.values())
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)

    async def get(self, data: dict[str, Any]) -> dict[str, Any]:
        if {"api_key", "api_sig", "sk", "token"} & data.keys():
            raise ValueError("Only unsigned Last.fm reads can use the shared client")
        params = {name: str(value) for name, value in data.items()}
        params["format"] = "json"
        params["method"] = params["method"].lower()
        key = tuple(sorted(params.items()))
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        task = self._pending.get(key)
        if task is None:
            task = asyncio.create_task(self._fetch(params))
            self._pending[key] = task

            def done(finished: asyncio.Task[dict[str, Any]]) -> None:
                self._pending.pop(key, None)
                if finished.cancelled() or finished.exception() is not None:
                    return
                if params["method"] != "user.getrecenttracks" or "to" in params:
                    self._cache[key] = finished.result()

            task.add_done_callback(done)
        # One cancelled command must not cancel another command's lookup.
        return await asyncio.shield(task)

    async def _next_key(self, previous: str | None) -> str:
        # Last.fm error 29 is IP-wide, not a separate budget for each key.
        while True:
            now = time.monotonic()
            delay = self._limited_until - now
            if delay > 3:
                raise commands.BadArgument(_LIMITED)
            if len(self._starts) == self._starts.maxlen:
                delay = max(delay, self._starts[0] + 1 - now)
            if delay <= 0:
                break
            await asyncio.sleep(delay)
        active = [k for k in self._keys if self._disabled_until.get(k, 0) <= now]
        if not active:
            raise commands.BadArgument(_UNAVAILABLE)
        key = next((k for k in active if k != previous), active[0])
        self._keys.remove(key)
        self._keys.append(key)
        self._starts.append(now)
        return key

    async def _fetch(self, params: dict[str, str]) -> dict[str, Any]:
        previous = None
        for attempt in range(2):
            async with self._slots:
                key = await self._next_key(previous)
                previous = key
                try:
                    async with self._session.get(
                        _URL,
                        params={**params, "api_key": key},
                        timeout=aiohttp.ClientTimeout(total=10),
                        allow_redirects=False,
                    ) as response:
                        status = response.status
                        retry_after = response.headers.get("Retry-After")
                        try:
                            result = await response.json(content_type=None)
                        except ValueError:
                            result = None
                except (aiohttp.ClientError, TimeoutError):
                    if attempt:
                        raise commands.BadArgument(_UNAVAILABLE) from None
                    continue

                error = str(result.get("error", "")) if isinstance(result, dict) else ""
                if status == 429 or error == "29":
                    self._limited_until = max(
                        self._limited_until,
                        time.monotonic() + _retry_after(retry_after),
                    )
                    if attempt:
                        raise commands.BadArgument(_LIMITED)
                    continue
                if error in {"10", "26"} or (status == 401 and not error):
                    self._disabled_until[key] = time.monotonic() + 900
                    continue
                if status >= 500 or error in {"11", "16"}:
                    if retry_after:
                        self._limited_until = max(
                            self._limited_until,
                            time.monotonic() + _retry_after(retry_after),
                        )
                    continue
                if status in {400, 403, 404} or error in {"6", "17"}:
                    raise commands.BadArgument(
                        "Last.fm couldn't find that item or profile. Check the name and profile visibility."
                    )
                if status != 200 or not isinstance(result, dict) or result.get("error"):
                    raise commands.BadArgument(_UNAVAILABLE)
                return result
        raise commands.BadArgument(_UNAVAILABLE)
