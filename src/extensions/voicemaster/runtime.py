"""Bot-owned music sessions and short-lived, opt-in queue recovery."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

from discord.ext import commands

from extensions.media_effects.audio_effects import (
    audio_effect_catalog,
    find_audio_effect,
)
from utils.credentials import PREFIX, decrypt_credential, encrypt_credential
from utils.paths import DOWNLOADS_ROOT

if TYPE_CHECKING:
    from core import Fishie

    from . import VoicePlayer, VoiceTrack


_RESUME_SECONDS = 15 * 60
_DRAINING = "Fishie is restarting soon. New music requests are paused."


@dataclass(slots=True)
class SavedQueue:
    channel_id: int
    dj_id: int | None
    expires: float
    tracks: list[VoiceTrack]


def _encode_track(track: VoiceTrack) -> dict[str, Any] | None:
    """Never serialize raw queries, paths, stream URLs, cookies, or headers."""
    data: dict[str, Any] = {"requester": track.requester_id}
    if track.local_path is not None:
        for effect in audio_effect_catalog():
            if track.local_path == effect.path:
                return {**data, "effect": effect.id}
        return None
    if track.search_title and track.search_artists:
        # Spotify album items are resolved lazily. Rebuild the search from
        # catalog fields, not the original search or a temporary audio link.
        return {
            **data,
            "song": track.search_title[:200],
            "artists": [artist[:200] for artist in track.search_artists[:10]],
            "album": track.search_album[:200],
            "duration": track.duration,
        }
    try:
        page = urlsplit(track.webpage_url or track.lookup)
        if page.hostname == "youtu.be":
            video = page.path.strip("/")
        elif page.hostname in {
            "www.youtube.com",
            "youtube.com",
            "music.youtube.com",
            "m.youtube.com",
        }:
            if page.path == "/watch":
                video = parse_qs(page.query).get("v", [""])[0]
            elif page.path.startswith(("/shorts/", "/embed/")):
                video = page.path.strip("/").split("/")[-1]
            else:
                return None
        else:
            return None
    except ValueError:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        return None
    return {**data, "youtube": video, "title": track.play_metadata()[1]}


def _decode_track(data: dict[str, Any]) -> VoiceTrack | None:
    from . import VoiceTrack

    requester = int(data["requester"])
    if "effect" in data:
        try:
            effect = find_audio_effect(str(int(data["effect"])), allow_random=False)
        except ValueError:
            return None
        return VoiceTrack(
            f"sfx:{effect.id}",
            str(effect.path),
            effect.display_name,
            requester,
            duration=effect.duration,
            local_path=effect.path,
        )
    if "song" in data:
        song, artists, album = data["song"], tuple(data["artists"]), data["album"]
        artist = ", ".join(artists)
        title = f"{artist} - {song}"[:200]
        return VoiceTrack(
            title,
            f"ytsearch5:{artist} {song} {album} official audio",
            title,
            requester,
            duration=data["duration"],
            search_title=song,
            search_artists=artists,
            search_album=album,
        )
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", data["youtube"]):
        return None
    url = f"https://www.youtube.com/watch?v={data['youtube']}"
    return VoiceTrack(url, url, data["title"], requester, webpage_url=url)


class MusicRuntime:
    """One owner for all player workers, even when the command cog changes."""

    def __init__(self) -> None:
        self.players: dict[int, VoicePlayer] = {}
        self.draining = False
        self.saved: dict[int, SavedQueue] = {}
        self.loaded = False
        self._pending_file: Path | None = None

    def set_draining(self, enabled: bool) -> None:
        self.draining = enabled
        # A cancelled handoff must not replay a stale queue on a later restart.
        if not enabled and self._pending_file is not None:
            self._pending_file.unlink(missing_ok=True)
            self._pending_file = None

    def require_available(self) -> None:
        if self.draining:
            raise commands.BadArgument(_DRAINING)

    def live_counts(self) -> dict[str, int]:
        active = queued = 0
        for player in self.players.values():
            pending = len(player.queue) + int(player.repeat_track is not None)
            queued += pending
            # A worker lives for ten idle minutes. It must not block a safe
            # restart once the last song has ended, nor should a dropped call.
            if (
                player.worker_lock.locked()
                or player.current is not None
                or player.source is not None
                or (
                    # Keep a worker finishing a skip/error notification on
                    # its original engine until it starts its idle timer.
                    (pending or player.idle_disconnect_task is None)
                    and player.voice
                    and player.voice.is_connected()
                    and player.worker
                    and not player.worker.done()
                )
            ):
                active += 1
        return {"music": active, "queued": queued}

    @staticmethod
    def _path(bot: Fishie) -> Path:
        return DOWNLOADS_ROOT / f".music-{bot.active_bot_id}.checkpoint"

    async def checkpoint(self, bot: Fishie) -> None:
        # Snapshot queue order on the event loop before yielding to the writer.
        now = time.time()
        queues = {gid: q for gid, q in self.saved.items() if q.expires > now}
        for guild_id, player in self.players.items():
            channel = player.voice.channel if player.voice else None
            if channel is not None and player.queue:
                queues[guild_id] = SavedQueue(
                    channel.id, player.dj_id, now + _RESUME_SECONDS, list(player.queue)
                )
        path = self._path(bot)
        write = asyncio.create_task(asyncio.to_thread(self._write, path, queues))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            await write
            path.unlink(missing_ok=True)
            raise
        self._pending_file = path

    @staticmethod
    def _write(path: Path, queues: dict[int, SavedQueue]) -> None:
        entries = []
        for guild, queue in queues.items():
            tracks = [item for track in queue.tracks if (item := _encode_track(track))]
            if tracks:
                entries.append(
                    [guild, queue.channel_id, queue.dj_id, queue.expires, tracks]
                )
        if not entries:
            path.unlink(missing_ok=True)
            return
        payload = encrypt_credential(json.dumps({"music_v1": entries}))
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(payload.encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    @staticmethod
    def _read(path: Path) -> dict[int, SavedQueue]:
        from . import MAX_QUEUE_SIZE

        try:
            token = path.read_text(encoding="ascii")
        except FileNotFoundError:
            return {}
        path.unlink()
        if not token.startswith(PREFIX):
            return {}
        recovered = {}
        now = time.time()
        for guild, channel, dj, expires, items in json.loads(
            decrypt_credential(token) or "{}"
        )["music_v1"]:
            if now < expires <= now + _RESUME_SECONDS:
                tracks = [
                    track
                    for item in items[:MAX_QUEUE_SIZE]
                    if (track := _decode_track(item))
                ]
                if tracks:
                    recovered[guild] = SavedQueue(channel, dj, expires, tracks)
        return recovered

    async def restore(self, bot: Fishie) -> None:
        if self.loaded:
            return
        self.loaded = True
        try:
            self.saved = await asyncio.to_thread(self._read, self._path(bot))
        except (OSError, RuntimeError, TypeError, KeyError, ValueError):
            bot.logger.warning("Discarded an unreadable music restart checkpoint.")
            return
        for guild, queue in self.saved.items():
            asyncio.get_running_loop().call_later(
                queue.expires - time.time(), self.saved.pop, guild, None
            )

    async def close(self) -> None:
        self.draining = True
        tasks = [
            task
            for player in self.players.values()
            for task in (player.worker, player.idle_disconnect_task, player.jam_task)
            if task is not None and not task.done()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await asyncio.gather(
            *(
                player.voice.disconnect(force=True)
                for player in self.players.values()
                if player.voice and player.voice.is_connected()
            ),
            return_exceptions=True,
        )
        self.players.clear()
