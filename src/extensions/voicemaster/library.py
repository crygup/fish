"""Private saved playlists and provider search for the voice player."""

from __future__ import annotations

import asyncio
import json
import math
import re
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit

import aiohttp
import discord
from discord.ext import commands

from extensions.context import Context, DisambiguatorView
from utils.paginator import LayoutPager

from .runtime import _decode_track, _encode_track

if TYPE_CHECKING:
    from . import VoiceMaster, VoiceTrack

PlaylistAction = Literal["view", "create", "save", "add", "remove", "play", "delete"]
NO_PINGS = discord.AllowedMentions.none()


def _soundcloud_url(value: str) -> str | None:
    try:
        page = urlsplit(value)
    except ValueError:
        return None
    if page.hostname in ("soundcloud.com", "www.soundcloud.com") and re.fullmatch(
        r"/[\w-]+/[\w-]+/?", page.path
    ):
        return "https://soundcloud.com" + page.path
    return None


async def search(cog: VoiceMaster, ctx: Context, source: str, query: str) -> None:
    from . import VoiceTrack

    query = query.strip()
    if not 1 <= len(query) <= 200:
        raise commands.BadArgument(
            "Search for a song or artist using up to 200 characters."
        )
    cog._require_voice_member(ctx.author)
    await ctx.defer()
    tracks: list[VoiceTrack] = []
    try:
        if source == "SoundCloud":
            results = await cog._extract_info("scsearch8:" + query, search_results=True)
            for item in results.get("entries", []):
                url = _soundcloud_url(
                    str(item.get("webpage_url") or item.get("url") or "")
                )
                if url and item.get("title"):
                    tracks.append(
                        VoiceTrack(
                            url,
                            url,
                            str(item["title"])[:200],
                            ctx.author.id,
                            webpage_url=url,
                            artist=item.get("uploader"),
                        )
                    )
        else:
            headers: dict[str, str] = {}
            params: dict[str, str | int] = {"q": query, "limit": 8}
            if source == "Spotify":
                token = ctx.bot.spotify_key
                if not token:
                    raise commands.BadArgument(
                        "Spotify search is currently unavailable. Try another source."
                    )
                endpoint = "https://api.spotify.com/v1/search"
                params.update(type="track", market="US")
                headers = {"Authorization": f"Bearer {token}"}
            elif source == "Apple Music":
                endpoint = "https://itunes.apple.com/search"
                params = {"entity": "song", "term": query, "limit": 8}
            else:
                endpoint = "https://api.deezer.com/search"
            async with ctx.session.get(
                endpoint,
                params=params,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=12),
            ) as response:
                response.raise_for_status()
                data = await response.json(content_type=None)
            if data.get("error"):
                raise commands.BadArgument(
                    f"{source} search is unavailable. Try another source."
                )
            for entry in (
                data.get("tracks", {}).get("items")
                or data.get("results")
                or data.get("data")
                or []
            )[:8]:
                if not isinstance(entry, dict):
                    continue
                title = (
                    entry.get("name") or entry.get("trackName") or entry.get("title")
                )
                artist = (
                    entry.get("artistName")
                    or (entry.get("artist") or {}).get("name")
                    or ", ".join(a["name"] for a in entry.get("artists", []))
                )
                if not title or not artist:
                    continue
                duration = (
                    entry.get("duration")
                    or (entry.get("trackTimeMillis") or entry.get("duration_ms") or 0)
                    / 1000
                )
                track = _decode_track(
                    dict(
                        requester=ctx.author.id,
                        song=title,
                        artists=[artist],
                        album=entry.get("collectionName")
                        or (entry.get("album") or {}).get("title")
                        or (entry.get("album") or {}).get("name")
                        or "",
                        duration=duration or None,
                    )
                )
                if track:
                    tracks.append(track)
    except (
        aiohttp.ClientError,
        asyncio.TimeoutError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
    ) as exc:
        raise commands.BadArgument(
            f"{source} search is unavailable. Try another source."
        ) from exc
    if not tracks:
        raise commands.BadArgument(f"No matching songs on {source}.")
    view = DisambiguatorView(
        ctx,
        tracks,
        lambda t: discord.SelectOption(
            label=t.title[:100],
            description=(t.artist or t.search_album or source)[:100],
        ),
    )
    view.message = await ctx.send(
        f"**{source}** · Choose a song", view=view, allowed_mentions=NO_PINGS
    )
    await view.wait()
    if view.selected is not None:
        await cog._enqueue_many(ctx, [view.selected], announce_first=True)
        await ctx.send(
            f"Queued **{discord.utils.escape_markdown(view.selected.title)}**.",
            allowed_mentions=NO_PINGS,
        )


def _save(track: VoiceTrack) -> dict[str, Any]:
    data = _encode_track(track)
    if not data:
        soundcloud = _soundcloud_url(track.webpage_url or track.lookup)
        if soundcloud:
            return dict(soundcloud=soundcloud, title=track.play_metadata()[1])
        raise commands.BadArgument(
            "Only catalog songs, YouTube tracks, public SoundCloud songs and built-in sound effects can be saved."
        )
    data.pop("requester", None)
    return data


def _load(data: dict[str, Any], uid: int) -> VoiceTrack:
    from . import VoiceTrack

    if "soundcloud" in data and (url := _soundcloud_url(data["soundcloud"])):
        return VoiceTrack(url, url, data["title"], uid, webpage_url=url)
    track = _decode_track({**data, "requester": uid})
    if not track:
        raise commands.BadArgument(
            "A track in this playlist is no longer available. Remove it before playing."
        )
    return track


class PlaylistPages:
    def __init__(self, title: str, lines: list[str]):
        self.title, self.lines = title, lines

    def get_max_pages(self) -> int:
        return max(1, math.ceil(len(self.lines) / 10))

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        start = page_number * 10
        text = "\n".join(self.lines[start : start + 10])
        items: list[discord.ui.Item[Any]] = [
            discord.ui.TextDisplay(f"## {self.title}"),
            discord.ui.TextDisplay(text or "No tracks yet."),
        ]
        if self.get_max_pages() > 1:
            items.extend(
                [
                    discord.ui.Separator(),
                    discord.ui.TextDisplay(
                        f"-# Page {page_number + 1}/{self.get_max_pages()}"
                    ),
                ]
            )
        return items


async def playlists(
    cog: VoiceMaster, ctx: Context, action: PlaylistAction, name: str, track: str
) -> None:
    uid = ctx.author.id
    name = " ".join(name.casefold().split())
    pool = ctx.bot.pool
    if not name and action == "view":
        rows = await pool.fetch(
            "SELECT name,jsonb_array_length(tracks) AS size FROM music_playlists WHERE user_id=$1 ORDER BY name",
            uid,
        )
        lines = [
            f"**{discord.utils.escape_markdown(r['name'])}** · {r['size']} track{'s' if r['size'] != 1 else ''}"
            for r in rows
        ]
        await LayoutPager(
            PlaylistPages("Your playlists", lines or ["No playlists yet."]), ctx=ctx
        ).start(e=True)
        return
    if not 1 <= len(name) <= 48:
        raise commands.BadArgument("Choose a playlist name up to 48 characters.")
    title = discord.utils.escape_markdown(name)
    await ctx.defer(ephemeral=action != "play")
    updates = []
    if action == "save" or action == "add" and not track:
        player = cog._active(ctx, manage=False)
        if player.current:
            updates.append(_save(player.current))
        if action == "save":
            updates.extend(_save(t) for t in player.queue)
        if not updates:
            raise commands.BadArgument("There's no song to save.")
    elif action == "add":
        resolved = await cog._resolve_query(ctx, track)
        updates.append(_save(await cog._track_from_query(ctx, resolved)))

    async with pool.acquire() as conn, conn.transaction():
        if action in ("create", "save"):
            await conn.execute("SELECT pg_advisory_xact_lock($1)", uid)
            if (
                await conn.fetchval(
                    "SELECT count(*) FROM music_playlists WHERE user_id=$1", uid
                )
                >= 25
            ):
                raise commands.BadArgument("You can have up to 25 playlists.")
            if len(updates) > 50:
                raise commands.BadArgument("A playlist holds at most 50 tracks.")
            created = await conn.fetchval(
                """INSERT INTO music_playlists (user_id,name,tracks)
                VALUES($1,$2,$3::jsonb) ON CONFLICT DO NOTHING RETURNING true""",
                uid,
                name,
                json.dumps(updates),
            )
            if not created:
                raise commands.BadArgument(
                    "You already have a playlist with that name."
                )
            items = updates
        else:
            raw = await conn.fetchval(
                "SELECT tracks::text FROM music_playlists WHERE user_id=$1 AND name=$2 FOR UPDATE",
                uid,
                name,
            )
            if raw is None:
                raise commands.BadArgument("Playlist not found.")
            items = json.loads(raw)
            if action == "delete":
                await conn.execute(
                    "DELETE FROM music_playlists WHERE user_id=$1 AND name=$2",
                    uid,
                    name,
                )
            if action in ("add", "remove"):
                if action == "remove":
                    if (
                        not track.isdecimal()
                        or len(track) > 2
                        or not 1 <= int(track) <= len(items)
                    ):
                        raise commands.BadArgument(
                            "Give the number of the track you want to remove."
                        )
                    del items[int(track) - 1]
                else:
                    if len(items) >= 50:
                        raise commands.BadArgument(
                            "A playlist holds at most 50 tracks."
                        )
                    items.extend(updates)
                await conn.execute(
                    "UPDATE music_playlists SET tracks=$3::jsonb WHERE user_id=$1 AND name=$2",
                    uid,
                    name,
                    json.dumps(items),
                )

    if action == "play":
        tracks = [_load(item, uid) for item in items]
        if not tracks:
            raise commands.BadArgument("This playlist is empty.")
        _, accepted = await cog._enqueue_many(ctx, tracks, announce_first=True)
        await ctx.send(
            f"Queued **{len(accepted)}/{len(tracks)}** tracks from **{title}**.",
            allowed_mentions=NO_PINGS,
        )
    elif action == "view":
        lines = []
        for i, item in enumerate(items, 1):
            try:
                label = _load(item, uid).title
            except commands.BadArgument:
                label = "Unavailable"
            lines.append(f"{i}. {discord.utils.escape_markdown(label)[:72]}")
        await LayoutPager(PlaylistPages(title, lines), ctx=ctx).start(e=True)
    else:
        text = (
            f"Deleted **{title}**."
            if action == "delete"
            else f"Saved **{title}** · {len(items)} track{'s' if len(items) != 1 else ''}"
        )
        await ctx.send(text, ephemeral=True, allowed_mentions=NO_PINGS)
