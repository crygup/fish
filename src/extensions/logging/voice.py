"""Event-driven call history with periodic checks of cached voice membership."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import asyncpg
import discord
from discord.ext import commands, tasks

from core import Cog, is_operational_guild
from services.privacy.deletions import PRIVACY_LOCK

# Both writers check eligibility in PostgreSQL under the same locks as opt-out
# and deletion, not a potentially stale settings cache.
_LOCK = """
    SELECT pg_advisory_xact_lock_shared($1),
           pg_advisory_xact_lock_shared(hashtext('fishie.voice_tracking'))
"""
_ELIGIBLE = """
    LEFT JOIN user_settings u ON u.user_id = v.user_id
    LEFT JOIN guild_settings g ON g.guild_id = v.guild_id
    LEFT JOIN opted_out o ON o.user_id = v.user_id
    LEFT JOIN guild_opted_out go ON go.guild_id = v.guild_id
    WHERE u.tracking_enabled IS NOT FALSE AND g.tracking_enabled IS NOT FALSE
      AND NOT EXISTS (
          SELECT FROM privacy_deletions d WHERE d.full_account AND d.restored_at IS NULL
            AND d.expires_at > now() AND ((d.scope = 'user' AND d.subject_id = v.user_id)
              OR (d.scope = 'guild' AND d.subject_id = v.guild_id))
      )
      AND NOT coalesce('voice' = ANY(o.items), false)
      AND NOT coalesce('voice' = ANY(go.items), false)
"""
_PLAY = f"""
    INSERT INTO voice_plays (guild_id, user_id, channel_id, played_at, kind, title, artist)
    SELECT v.guild_id, v.user_id, $3, $4, $5, $6, $7
    FROM (VALUES ($1::bigint, $2::bigint)) AS v(guild_id, user_id)
    {_ELIGIBLE}
"""
_CHANGES = f"""
WITH eligible AS (
    SELECT v.* FROM unnest($1::bigint[], $2::bigint[], $3::bigint[],
                           $4::boolean[], $5::boolean[], $6::boolean[])
        AS v(guild_id, user_id, channel_id, sharing, muted, deafened)
    {_ELIGIBLE}
), active AS (
    SELECT * FROM voice_sessions
    WHERE left_at IS NULL
      AND ($7::bigint IS NULL OR guild_id = $7)
      AND ($8::bigint IS NULL OR user_id = $8)
      AND NOT guild_id = ANY($9::bigint[])
)
SELECT a.id, a.channel_id AS previous_channel, a.joined_at, e.*,
       a.screen_share_since, a.mute_since, a.deafen_since,
       a.screen_share_time, a.mute_time, a.deafen_time
FROM active a
FULL JOIN eligible e USING (guild_id, user_id)
WHERE a.channel_id IS DISTINCT FROM e.channel_id
   OR (a.screen_share_since IS NOT NULL) IS DISTINCT FROM e.sharing
   OR (a.mute_since IS NOT NULL) IS DISTINCT FROM e.muted
   OR (a.deafen_since IS NOT NULL) IS DISTINCT FROM e.deafened
"""

_TIMERS = """
    UPDATE voice_sessions SET
        screen_share_time = screen_share_time + CASE WHEN NOT v.sharing
            THEN greatest($5 - screen_share_since, interval '0') ELSE interval '0' END,
        screen_share_since = CASE WHEN v.sharing THEN coalesce(screen_share_since, $5) END,
        mute_time = mute_time + CASE WHEN NOT v.muted
            THEN greatest($5 - mute_since, interval '0') ELSE interval '0' END,
        mute_since = CASE WHEN v.muted THEN coalesce(mute_since, $5) END,
        deafen_time = deafen_time + CASE WHEN NOT v.deafened
            THEN greatest($5 - deafen_since, interval '0') ELSE interval '0' END,
        deafen_since = CASE WHEN v.deafened THEN coalesce(deafen_since, $5) END
    FROM unnest($1::bigint[], $2::boolean[], $3::boolean[], $4::boolean[])
        AS v(session_id, sharing, muted, deafened)
    WHERE id = v.session_id AND left_at IS NULL
"""

VoiceSnapshot = tuple[int, int, int, bool, bool, bool]


def _snapshot(
    guild_id: int, user_id: int, channel_id: int, state: discord.VoiceState
) -> VoiceSnapshot:
    return (
        guild_id,
        user_id,
        channel_id,
        bool(state.self_stream),
        state.self_mute or state.mute,
        state.self_deaf or state.deaf,
    )


class VoiceHistory(Cog):
    _voice_lock: asyncio.Lock
    _voice_disconnected = False

    async def cog_load(self) -> None:
        if not self.bot.is_legacy_bot:
            self.reconcile_voice.start()

    async def cog_unload(self) -> None:
        self.reconcile_voice.cancel()

    @tasks.loop(minutes=5)
    async def reconcile_voice(self) -> None:
        """Repair missed events without polling Discord or restarting active sessions."""
        try:
            await self._sync_voice()
        except Exception:
            self.bot.logger.exception("Failed to reconcile voice sessions")

    @commands.Cog.listener("on_voice_play_started")
    async def voice_play_started(
        self,
        guild_id: int,
        user_id: int,
        channel_id: int,
        played_at: datetime,
        kind: str,
        title: str,
        artist: str | None,
    ) -> None:
        if self.bot.is_legacy_bot or is_operational_guild(guild_id):
            return
        async with self.bot.pool.acquire() as conn, conn.transaction():
            await conn.execute(_LOCK, PRIVACY_LOCK)
            await conn.execute(
                _PLAY, guild_id, user_id, channel_id, played_at, kind, title, artist
            )

    async def _record_voice(
        self,
        observed: datetime,
        present: list[VoiceSnapshot],
        *,
        guild_id: int | None = None,
        user_id: int | None = None,
        unavailable: tuple[int, ...] = (),
    ) -> asyncpg.Record | None:
        if self.bot.is_legacy_bot or is_operational_guild(guild_id):
            return None
        # Serialize snapshots and rapid moves in gateway order. Retrying uses
        # the same timestamp and is safe even if a commit response was lost.
        async with self._voice_lock:
            for attempt in range(3):
                try:
                    async with self.bot.pool.acquire() as conn, conn.transaction():
                        await conn.execute(_LOCK, PRIVACY_LOCK)
                        changes = await conn.fetch(
                            _CHANGES,
                            *(zip(*present) if present else ([], [], [], [], [], [])),
                            guild_id,
                            user_id,
                            unavailable,
                        )
                        moved = [
                            r
                            for r in changes
                            if r["previous_channel"] != r["channel_id"]
                        ]
                        closed = [r["id"] for r in moved if r["id"] is not None]
                        opened = [r for r in moved if r["channel_id"] is not None]
                        toggled = [
                            r
                            for r in changes
                            if r["previous_channel"] == r["channel_id"]
                        ]
                        if toggled:
                            await conn.execute(
                                _TIMERS,
                                [r["id"] for r in toggled],
                                [r["sharing"] for r in toggled],
                                [r["muted"] for r in toggled],
                                [r["deafened"] for r in toggled],
                                observed,
                            )
                        if closed:
                            await conn.execute(
                                """UPDATE voice_sessions SET left_at=greatest(joined_at, $2)
                                   WHERE id=ANY($1::bigint[]) AND left_at IS NULL""",
                                closed,
                                observed,
                            )
                        if opened:
                            await conn.execute(
                                """INSERT INTO voice_sessions (guild_id, user_id, channel_id, joined_at,
                                                              screen_share_since, mute_since, deafen_since)
                                   SELECT guild_id, user_id, channel_id, $7::timestamptz,
                                          CASE WHEN sharing THEN $7 END, CASE WHEN muted THEN $7 END,
                                          CASE WHEN deafened THEN $7 END
                                   FROM unnest($1::bigint[], $2::bigint[], $3::bigint[],
                                               $4::boolean[], $5::boolean[], $6::boolean[])
                                        AS v(guild_id, user_id, channel_id, sharing, muted, deafened)
                                   ON CONFLICT (guild_id, user_id) WHERE left_at IS NULL DO NOTHING""",
                                [r["guild_id"] for r in opened],
                                [r["user_id"] for r in opened],
                                [r["channel_id"] for r in opened],
                                [r["sharing"] for r in opened],
                                [r["muted"] for r in opened],
                                [r["deafened"] for r in opened],
                                observed,
                            )
                    # The logger needs the pre-update clocks, not a second query
                    # that might already be looking at the next channel.
                    return changes[0] if guild_id and user_id and changes else None
                except (asyncpg.PostgresConnectionError, ConnectionError, TimeoutError):
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.5 * (attempt + 1))

    @commands.Cog.listener("on_voice_state_update")
    async def voice_history_change(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        # Send one event to the configured moderation logger even when this
        # member has no saved history or recording is unavailable.
        times: dict[str, timedelta] = {}
        try:
            times = await self._track_member_voice(member, before, after)
        finally:
            self.bot.dispatch("voice_log_update", member, before, after, times)

    async def _track_member_voice(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> dict[str, timedelta]:
        guild = member.guild
        if (
            member.bot
            or guild.unavailable
            or self.bot.get_guild(guild.id) is not guild
            or guild.me is None
        ):
            return {}
        # Even a state-only event can be the first evidence of a missed join.
        present = []
        if after.channel and after.channel.permissions_for(guild.me).view_channel:
            present.append(_snapshot(guild.id, member.id, after.channel.id, after))
        observed = discord.utils.utcnow()
        row = await self._record_voice(
            observed, present, guild_id=guild.id, user_id=member.id
        )
        if (
            not row
            or not before.channel
            or row["previous_channel"] != before.channel.id
        ):
            return {}
        if after.channel and after.channel.id != row["channel_id"]:
            return {}
        left = before.channel != after.channel
        times = {}
        if left:
            times["total"] = max(observed - row["joined_at"], timedelta())
        for key, active in (
            ("screen_share", "sharing"),
            ("mute", "muted"),
            ("deafen", "deafened"),
        ):
            start = row[f"{key}_since"]
            elapsed = max(observed - start, timedelta()) if start else timedelta()
            if left:
                elapsed += row[f"{key}_time"]
            elif row[active]:
                continue
            if elapsed:
                times[key] = elapsed
        return times

    async def _sync_voice(
        self, user_id: int | None = None, guild_id: int | None = None
    ) -> None:
        if (
            self._voice_disconnected
            or not self.bot.is_ready()
            or self.bot.is_legacy_bot
        ):
            return
        observed = discord.utils.utcnow()
        present: list[VoiceSnapshot] = []
        unavailable: list[int] = []
        guilds = (
            self.bot.guilds if guild_id is None else (self.bot.get_guild(guild_id),)
        )
        for guild in guilds:
            if guild is None:
                return  # A late event for a guild we've already left.
            if guild.unavailable or is_operational_guild(guild) or guild.me is None:
                unavailable.append(guild.id)
                continue
            if user_id is not None:
                member = guild.get_member(user_id)
                state = member.voice if member and not member.bot else None
                if (
                    state
                    and state.channel
                    and state.channel.permissions_for(guild.me).view_channel
                ):
                    present.append(
                        _snapshot(guild.id, user_id, state.channel.id, state)
                    )
            else:
                for channel in (*guild.voice_channels, *guild.stage_channels):
                    if not channel.permissions_for(guild.me).view_channel:
                        continue
                    present.extend(
                        _snapshot(guild.id, m.id, channel.id, state)
                        for m in channel.members
                        if not m.bot and (state := m.voice) and state.channel == channel
                    )
        await self._record_voice(
            observed,
            present,
            guild_id=guild_id,
            user_id=user_id,
            unavailable=tuple(unavailable),
        )

    @commands.Cog.listener("on_disconnect")
    async def voice_history_disconnected(self) -> None:
        # is_ready() can remain true while the gateway cache is being rebuilt.
        self._voice_disconnected = True

    @commands.Cog.listener("on_ready")
    @commands.Cog.listener("on_resumed")
    async def voice_history_ready(self) -> None:
        self._voice_disconnected = False
        await self._sync_voice()

    @commands.Cog.listener("on_guild_available")
    @commands.Cog.listener("on_guild_join")
    async def voice_history_available(self, guild: discord.Guild) -> None:
        await self._sync_voice(guild_id=guild.id)

    @commands.Cog.listener("on_guild_remove")
    async def voice_history_removed(self, guild: discord.Guild) -> None:
        # A confirmed removal ends only this guild's intervals, even during replay.
        await self._record_voice(discord.utils.utcnow(), [], guild_id=guild.id)

    @commands.Cog.listener("on_guild_channel_delete")
    async def voice_history_channel_deleted(
        self, channel: discord.abc.GuildChannel
    ) -> None:
        if isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
            await self._sync_voice(guild_id=channel.guild.id)

    @commands.Cog.listener("on_voice_tracking_enabled")
    async def voice_history_enabled(
        self, user_id: int | None, guild_id: int | None
    ) -> None:
        await self._sync_voice(user_id, guild_id)
