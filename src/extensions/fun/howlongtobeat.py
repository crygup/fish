"""HowLongToBeat lookups using the public HLTB for Steam data snapshot."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import re
import time
import unicodedata
import zlib
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from io import BytesIO
from operator import attrgetter
from typing import TYPE_CHECKING, Any

import aiohttp
import discord
from discord.ext import commands

from utils.discovery import label
from utils.network import ResponseTooLarge, read_bounded_response
from utils.paginator import LayoutPager

if TYPE_CHECKING:
    from extensions.context import Context


# https://github.com/DevLn737/hltb-for-steam-unofficial
_SOURCE = "https://devln737.github.io/hltb-for-steam-unofficial/data/v2/"
_GAME = "https://howlongtobeat.com/game/"
_CATEGORIES = ("Main story", "Main + extras", "Completionist")
_BY_TITLE = attrgetter("key")
_ROMAN = {
    n: str(i)
    for i, n in enumerate(
        "i ii iii iv v vi vii viii ix x xi xii xiii xiv xv xvi".split(), 1
    )
}
_LINK = re.compile(
    r"(?:https?://)?(?:www\.)?(howlongtobeat\.com/game|store\.steampowered\.com/app)/(\d{1,10})(?:[/?#].*)?",
    re.I,
)


def _key(title: str) -> str:
    text = unicodedata.normalize("NFKD", title.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’")
    words: list[str] = re.findall(r"[^\W\d_]+|\d+", text.replace("&", " and "))
    return " ".join(_ROMAN.get(w, w) if i else w for i, w in enumerate(words))


def _duration(minutes: int) -> str:
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes}m"
    return f"{hours:,}h" + (f" {minutes}m" if minutes else "")


@dataclass(frozen=True, slots=True)
class GameTime:
    id: int
    title: str
    key: str
    minutes: tuple[int, int, int]

    @property
    def url(self) -> str:
        return f"{_GAME}{self.id}"


def _integer(stream: BytesIO) -> int:
    """Snapshot v7 stores unsigned integers as variable-length 7-bit groups."""
    number = 0
    for shift in range(0, 35, 7):
        byte = stream.read(1)[0]
        number |= (byte & 127) << shift
        if byte < 128:
            return number
    raise ValueError("Invalid snapshot integer")


@dataclass(slots=True)
class Catalog:
    games: dict[int, GameTime]
    steam: dict[int, GameTime]
    _titles: list[GameTime] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._titles = sorted(self.games.values(), key=_BY_TITLE)

    @classmethod
    def decode(cls, manifest: dict[str, Any], pack: bytes) -> Catalog:
        if (
            manifest["schema"] != 7
            or len(manifest["entries"]) > 64
            or len(pack) != manifest["pack"]["bytes"]
            or hashlib.sha256(pack).hexdigest() != manifest["pack"]["sha256"]
        ):
            raise ValueError("Invalid HLTB snapshot")

        games: dict[int, GameTime] = {}
        steam: dict[int, GameTime] = {}
        locations: dict[int, GameTime] = {}
        # Decode titles before Steam references, regardless of manifest order.
        for entry in sorted(manifest["entries"], key=lambda e: e["kind"] != "title"):
            start = entry["offset"]
            block = pack[start : start + entry["compressedBytes"]]
            with gzip.GzipFile(fileobj=BytesIO(block)) as gz:
                data = gz.read(512_001)
            if len(data) > 512_000 or len(data) != entry["uncompressedBytes"]:
                raise ValueError("Invalid HLTB block")
            stream = BytesIO(data)
            magic = stream.read(4)
            count = _integer(stream)
            if count != entry["entries"] or count > 16_384:
                raise ValueError("Invalid HLTB record count")
            if magic == b"HT7T":
                bucket = int(entry["name"], 16)
                previous = b""
                for index in range(count):
                    # Adjacent names share a UTF-8 prefix, not a character count.
                    prefix, size = _integer(stream), _integer(stream)
                    if prefix > len(previous) or not 0 < prefix + size <= 1024:
                        raise ValueError("Invalid HLTB title")
                    previous = previous[:prefix] + stream.read(size)
                    title = previous.decode()
                    game_id = _integer(stream)
                    times = (_integer(stream), _integer(stream), _integer(stream))
                    for _ in range(4):  # Check date and three change markers.
                        _integer(stream)
                    game = GameTime(game_id, title, _key(title), times)
                    games[game_id] = locations[(bucket << 16) | index] = game
            elif magic == b"HT7S":
                app_id = 0
                for _ in range(count):
                    app_id += _integer(stream)
                    steam[app_id] = locations[_integer(stream)]
            else:
                raise ValueError("Unknown HLTB block")
            if stream.read(1):
                raise ValueError("Trailing HLTB data")
        if not games or len(games) != manifest["entryCount"]:
            raise ValueError("Incomplete HLTB snapshot")
        return cls(games, steam)

    def search(self, query: str, *, suggestions: bool = False) -> list[GameTime]:
        query = query.strip().strip("<>")
        if match := _LINK.fullmatch(query):
            source = self.steam if match[1].lower().endswith("/app") else self.games
            game = source.get(int(match[2]))
            return [game] if game else []
        key = _key(query)
        if not key or "://" in query:
            return []

        first = bisect_left(self._titles, key, key=_BY_TITLE)
        last = bisect_right(self._titles, key, lo=first, key=_BY_TITLE)
        exact = self._titles[first:last]
        exact.sort(key=lambda g: (not any(g.minutes), g.id))
        if (exact and not suggestions) or len(key) < 2:
            return exact[:10]

        # Match complete words so "Portal 2" never turns into "Portal 20".
        boundary = re.compile(r"\b" + re.escape(key) + ("" if suggestions else r"\b"))
        partial = (
            g
            for g in self.games.values()
            if key in g.key and g.key != key and boundary.search(g.key)
        )

        def rank(game: GameTime) -> tuple:
            title = game.key.removeprefix("the ").removesuffix(" version")
            return (
                not any(game.minutes),
                title != key,
                ":" not in game.title or _key(game.title.partition(":")[0]) != key,
                not title.startswith(key),
                len(title),
                game.id,
            )

        return (exact + sorted(partial, key=rank))[:10]


async def _fetch(session: aiohttp.ClientSession, path: str, limit: int) -> bytes:
    async with session.get(_SOURCE + path, allow_redirects=False) as response:
        if response.status != 200:
            raise ValueError(f"HLTB returned HTTP {response.status}")
        return await read_bounded_response(response, limit)


class HowLongToBeat:
    def __init__(self) -> None:
        self.catalog: Catalog | None = None
        self._version = ""
        self._next_check = 0.0
        self._lock = asyncio.Lock()

    async def _refresh(self, session: aiohttp.ClientSession) -> None:
        latest = json.loads(await _fetch(session, "stable.json", 4096))
        version = latest["snapshotVersion"]
        if not re.fullmatch(r"\d{4}\.\d{2}\.\d{2}\.\d{1,10}", version):
            raise ValueError("Invalid HLTB version")
        if self.catalog and self._version == version:
            return
        base = f"versions/{version}/"
        manifest = await _fetch(session, base + "manifest.json", 128_000)
        if hashlib.sha256(manifest).hexdigest() != latest["manifestSha256"]:
            raise ValueError("Invalid HLTB manifest")
        pack = await _fetch(session, base + "snapshot.pack", 4_000_000)
        self.catalog = await asyncio.to_thread(
            Catalog.decode, json.loads(manifest), pack
        )
        self._version = version

    async def get_catalog(self, session: aiohttp.ClientSession) -> Catalog:
        # Share cold starts. Once loaded, keep serving the previous snapshot
        # during an update or a temporary outage.
        if time.monotonic() >= self._next_check and not (
            self.catalog and self._lock.locked()
        ):
            async with self._lock:
                if time.monotonic() >= self._next_check:
                    try:
                        async with asyncio.timeout(15):
                            await self._refresh(session)
                    except (
                        aiohttp.ClientError,
                        TimeoutError,
                        ResponseTooLarge,
                        OSError,
                        EOFError,
                        zlib.error,
                        ValueError,
                        TypeError,
                        LookupError,
                    ):
                        logging.getLogger(__name__).warning(
                            "Could not refresh HowLongToBeat", exc_info=True
                        )
                        self._next_check = time.monotonic() + (
                            900 if self.catalog else 60
                        )
                    else:
                        self._next_check = time.monotonic() + 86400
        if not self.catalog:
            raise commands.BadArgument(
                "Couldn't load game times. Try again in a minute."
            )
        return self.catalog

    async def send(self, ctx: Context, query: str) -> None:
        if not query.strip() or len(query) > 250:
            raise commands.BadArgument("Enter a game name or link.")
        async with ctx.typing():
            catalog = await self.get_catalog(ctx.bot.session)
            games = await asyncio.to_thread(catalog.search, query)
            if not games:
                raise commands.BadArgument("No matching game on HowLongToBeat.")
            await LayoutPager(GamePages(games), ctx=ctx).start()

    async def suggest(self, current: str) -> list[discord.app_commands.Choice[str]]:
        if self.catalog is None or not 2 <= len(current.strip()) <= 100:
            return []
        games = await asyncio.to_thread(self.catalog.search, current, suggestions=True)
        choices = []
        for game in games:
            name = game.title
            if sum(other.title == name for other in games) > 1:
                hint = (
                    _duration(game.minutes[0]) if game.minutes[0] else "No story time"
                )
                name = f"{name} · {hint}"
            choices.append(discord.app_commands.Choice(name=name[:100], value=game.url))
        return choices


@dataclass(slots=True)
class GamePages:
    games: list[GameTime]

    def get_max_pages(self) -> int:
        return len(self.games)

    def format_page(self, page_number: int) -> list[discord.ui.Item]:
        game = self.games[page_number]
        rows = [
            f"**{category}:** {_duration(minutes)}"
            for category, minutes in zip(_CATEGORIES, game.minutes)
            if minutes
        ]
        items: list[discord.ui.Item] = [
            discord.ui.TextDisplay(f"## [{label(game.title, 160)}]({game.url})"),
            discord.ui.TextDisplay("\n".join(rows) or "No completion times yet."),
        ]
        if len(self.games) > 1:
            items.append(
                discord.ui.TextDisplay(f"-# {page_number + 1}/{len(self.games)}")
            )
        return items
