from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import discord
from discord.ext import commands, tasks

from core import Cog, is_operational_guild
from core.deletions import PRIVACY_LOCK
from core.handoff import is_legacy_instance

_RECORD = "SELECT record_presence($1, $2, $3, $4, $5)"
Change = tuple[int, int, str | None, datetime, bool]
Key = tuple[int, int]


class StatusCog(Cog):
    _presence_lock: asyncio.Lock
    _presence_cache: dict[Key, tuple[str, bool]]
    _presence_disconnected = False
    _last_presence_scan: datetime | None = None
    _last_heartbeat: datetime | None = None

    def _observation(
        self, user_id: int, guild_id: int, client: discord.ClientStatus
    ) -> tuple[str, bool] | None:
        cache = self.bot.db_cache
        if (
            (self.bot.user and user_id == self.bot.user.id)
            or cache.user_tracking_opted_out(user_id, "status")
            or not cache.guild_tracking_enabled(guild_id, "status")
        ):
            return None
        status = client.raw_status
        if status == "invisible":
            status = "offline"
        if status not in {"offline", "online", "idle", "dnd"}:
            return None
        # A short duration alone says nothing about the device. Never infer
        # activity for offline/invisible users from their client fields.
        mobile = status != "offline" and client.mobile in {"online", "idle", "dnd"}
        return status, mobile

    async def _store_changes(self, changes: list[Change]) -> None:
        for batch in discord.utils.as_chunks(changes, 250):
            async with self.bot.pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", PRIVACY_LOCK)
                await conn.executemany(_RECORD, batch)
            for user, guild, status, _, mobile in batch:
                if status is None:
                    self._presence_cache.pop((user, guild), None)
                else:
                    self._presence_cache[user, guild] = status, mobile

    @commands.Cog.listener("on_raw_presence_update")
    async def _on_raw_presence_update(self, event: discord.RawPresenceUpdateEvent) -> None:
        # event.client_status is the individual dispatch, unlike the mutable
        # cached Member which may already contain the *next* update.
        if (
            is_legacy_instance(self.bot)
            or event.guild_id is None
            or event.guild is None
            or event.guild.unavailable
            or is_operational_guild(event.guild_id)
        ):
            return
        key = event.user_id, event.guild_id
        observed = discord.utils.utcnow()
        async with self._presence_lock:
            state = self._observation(*key, event.client_status)
            if state is None or self.bot.get_guild(event.guild_id) is not event.guild:
                return
            # Discord may replay gateway events *before* dispatching on_resumed.
            if not self._last_heartbeat or observed - self._last_heartbeat > timedelta(minutes=2):
                await self._heartbeat_locked(observed)
            status, mobile = state
            previous = self._presence_cache.get(key)
            if previous and previous[0] == status and (previous[1] or not mobile):
                return
            await self._store_changes([(*key, status, observed, mobile)])

    @commands.Cog.listener("on_raw_member_remove")
    async def _close_member_status(self, event: discord.RawMemberRemoveEvent) -> None:
        if is_legacy_instance(self.bot) or is_operational_guild(event):
            return
        observed = discord.utils.utcnow()
        async with self._presence_lock:
            await self._store_changes([(event.user.id, event.guild_id, None, observed, False)])

    @commands.Cog.listener("on_guild_remove")
    @commands.Cog.listener("on_guild_unavailable")
    async def _close_guild_statuses(self, guild: discord.Guild) -> None:
        if is_legacy_instance(self.bot) or is_operational_guild(guild):
            return
        observed = discord.utils.utcnow()
        async with self._presence_lock:
            await self._finish_statuses(observed, guild.id)

    async def _finish_statuses(self, end: datetime, guild_id: int | None = None) -> None:
        async with self.bot.pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock_shared($1)", PRIVACY_LOCK)
            await conn.execute("SELECT finish_presence($1, NULL, $2)", end, guild_id)
        self._presence_cache = {
            k: v for k, v in self._presence_cache.items()
            if guild_id is not None and k[1] != guild_id
        }

    async def _sync_statuses(self, guild_id: int | None = None) -> None:
        """Compare cached Discord members to open intervals without polling Discord."""
        async with self._presence_lock:
            if self._presence_disconnected or not self.bot.is_ready():
                return
            observed = discord.utils.utcnow()
            # Snapshot before awaiting the database. Otherwise an event queued
            # during the query can appear to have happened before this scan.
            snapshot: dict[Key, tuple[str, bool]] = {}
            guilds = self.bot.guilds if guild_id is None else [self.bot.get_guild(guild_id)]
            for guild in guilds:
                if guild is None or guild.unavailable or is_operational_guild(guild):
                    continue
                for member in guild.members:
                    state = self._observation(member.id, guild.id, member.client_status)
                    if state is not None:
                        snapshot[member.id, guild.id] = state
            rows = await self.bot.pool.fetch(
                """SELECT user_id, guild_id, status::text AS status, mobile_seen
                   FROM user_status_active WHERE $1::bigint IS NULL OR guild_id=$1""",
                guild_id,
            )
            active = {
                (r["user_id"], r["guild_id"]): (r["status"], bool(r["mobile_seen"]))
                for r in rows
            }
            if guild_id is None:
                self._presence_cache = active.copy()
            else:
                self._presence_cache.update(active)
            changes: list[Change] = []
            for key, (status, mobile) in snapshot.items():
                previous = active.pop(key, None)
                if not previous or previous[0] != status or (mobile and not previous[1]):
                    changes.append((*key, status, observed, mobile))
            for user, server in active:
                current = self.bot.get_guild(server)
                if current is not None and (
                    current.unavailable or (not current.chunked and current.get_member(user) is None)
                ):
                    continue
                changes.append((user, server, None, observed, False))
            await self._store_changes(changes)
            if guild_id is None:
                self._last_presence_scan = observed

    @commands.Cog.listener("on_guild_join")
    @commands.Cog.listener("on_guild_available")
    async def _sync_guild_presence(self, guild: discord.Guild) -> None:
        if not is_legacy_instance(self.bot) and not is_operational_guild(guild):
            await self._sync_statuses(guild.id)

    @commands.Cog.listener("on_disconnect")
    async def _presence_disconnect(self) -> None:
        self._presence_disconnected = True

    @commands.Cog.listener("on_ready")
    @commands.Cog.listener("on_resumed")
    async def _presence_connected(self) -> None:
        if not is_legacy_instance(self.bot):
            self._presence_disconnected = False
            self._last_presence_scan = None
            await self._check_presence()

    async def _heartbeat_locked(self, now: datetime) -> None:
        previous = await self.bot.pool.fetchval(
            "SELECT observed_at FROM presence_heartbeat WHERE singleton"
        )
        if previous and now - previous > timedelta(minutes=2):
            await self._finish_statuses(previous)
            self._last_presence_scan = None
        await self.bot.pool.execute(
            """INSERT INTO presence_heartbeat (observed_at) VALUES ($1)
               ON CONFLICT (singleton) DO UPDATE SET observed_at=excluded.observed_at""",
            now,
        )
        self._last_heartbeat = now

    async def _check_presence(self) -> None:
        if self._presence_disconnected or not self.bot.is_ready():
            return
        async with self._presence_lock:
            now = discord.utils.utcnow()
            await self._heartbeat_locked(now)
        if not self._last_presence_scan or now - self._last_presence_scan >= timedelta(minutes=5):
            await self._sync_statuses()

    @tasks.loop(seconds=30)
    async def presence_heartbeat(self) -> None:
        try:
            await self._check_presence()
        except Exception:
            self.bot.logger.exception("Failed to reconcile Discord presence")
