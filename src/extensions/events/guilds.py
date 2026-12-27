from __future__ import annotations

import asyncio
import datetime
import re
from collections.abc import Callable, Iterable
from typing import cast

import discord
from discord.abc import Messageable
from discord.ext import commands, tasks

from core import Cog, is_operational_guild


class Guilds(Cog):
    MIN_HUMAN_MEMBERS = 6
    MAX_UNIQUE_USERS = 8_500
    TRUSTED_ADMINS = (766953372309127168, 671777334906454026)

    allowed_guilds = [1159760133895766049]
    # This user is trusted to add Fishie to small guilds.  The ID is checked
    # against the recent bot-add audit entry before the membership threshold.
    allowed_adders = {427951571025002497}

    def __init__(self) -> None:
        # Guilds is mixed into the single Events cog.  Keep these sets on the
        # cog rather than in module globals so a reload does not leak state
        # between bot instances.
        super().__init__()
        self._capacity_baseline_guilds: set[int] = set()
        self._capacity_baseline_ready = False
        self._capacity_exempt_guilds: set[int] = set()
        self._legacy_handoff_left: set[int] = set()

    async def _trusted_join(self, guild: discord.Guild, added_by: int | None) -> bool:
        vips = self.bot.command_vips
        if (
            guild.owner_id in self.TRUSTED_ADMINS
            or guild.owner_id in vips
            or added_by in vips
        ):
            return True
        missing = []
        for user_id in self.TRUSTED_ADMINS:
            member = guild.get_member(user_id)
            if member is None:
                missing.append(user_id)
            elif member.guild_permissions.administrator:
                return True
        if not guild.chunked:
            for user_id in missing:
                try:
                    member = await guild.fetch_member(user_id)
                except discord.HTTPException:
                    continue
                if member.guild_permissions.administrator:
                    return True
        return False

    def _handoff_target(self) -> int | None:
        """Only reconcile distinct applications when signed in as the expected bot."""
        try:
            current, previous = self.bot.new_bot_id, self.bot.legacy_bot_id
        except (TypeError, ValueError):
            return None
        if current == previous or min(current, previous) <= 0:
            return None
        if self.bot.is_legacy_bot and self.bot.active_bot_id == previous:
            return current
        if self.bot.is_new_bot and self.bot.active_bot_id == current:
            return previous
        return None

    @staticmethod
    async def _member_present_remotely(guild: discord.Guild, member_id: int) -> bool:
        # GUILD_CREATE can arrive before the full member cache.
        if guild.get_member(member_id) is not None:
            return True
        try:
            await guild.fetch_member(member_id)
        except discord.HTTPException:
            return False
        return True

    def _is_capacity_exempt(self, guild: discord.Guild) -> bool:
        """Return whether a guild is exempt from replacement capacity checks.

        The operations guild is never part of the public capacity pool.  A
        guild that already contains the legacy bot is also exempt: this is
        the migration hand-off case where the administrator explicitly
        allowed the replacement to join an existing Fishie server.  Keep the
        exemption after the legacy bot leaves so the hourly pass cannot evict
        a guild during the hand-off.
        """

        if is_operational_guild(guild):
            return True
        guild_id = int(guild.id)
        if guild_id in self._capacity_exempt_guilds:
            return True
        previous = self._handoff_target() if self.bot.is_new_bot else None
        if previous is not None and guild.get_member(previous) is not None:
            self._capacity_exempt_guilds.add(guild_id)
            return True
        return False

    @classmethod
    def _max_unique_humans(cls, guilds: Iterable[discord.Guild]) -> int:
        """Return a safe upper bound for unique human members in *guilds*.

        Member caches can be partial immediately after a guild join.  Count
        known non-bot IDs exactly and conservatively account for uncached
        members using ``member_count`` so an over-capacity guild cannot slip
        through merely because chunking has not completed yet.
        """

        known: set[int] = set()
        uncached = 0
        seen_guilds: set[int] = set()
        for guild in guilds:
            if is_operational_guild(guild):
                continue
            try:
                guild_id = int(guild.id)
            except (AttributeError, TypeError, ValueError):
                guild_id = None
            # A caller may pass a candidate guild that is already present in
            # ``bot.guilds``.  Counting its uncached member range twice would
            # falsely evict the candidate near the capacity boundary.
            if guild_id is not None:
                if guild_id in seen_guilds:
                    continue
                seen_guilds.add(guild_id)
            members = list(getattr(guild, "members", ()) or ())
            for member in members:
                if getattr(member, "bot", False):
                    continue
                try:
                    known.add(int(member.id))
                except (TypeError, ValueError):
                    continue
            member_count = getattr(guild, "member_count", None)
            if isinstance(member_count, int) and member_count > len(members):
                # This is intentionally an upper bound.  We cannot identify
                # uncached bot members, so counting all missing entries is the
                # only safe option before a guild is fully chunked.
                uncached += member_count - len(members)
        return len(known) + uncached

    async def _over_capacity(self, guild: discord.Guild) -> bool:
        configured_guilds = cast(
            Iterable[discord.Guild], getattr(self.bot, "guilds", ()) or ()
        )
        guilds: list[discord.Guild] = [
            item for item in configured_guilds if not is_operational_guild(item)
        ]
        if not is_operational_guild(guild) and guild not in guilds:
            guilds.append(guild)
        return self._max_unique_humans(guilds) > self.MAX_UNIQUE_USERS

    @staticmethod
    def _guild_join_sort_key(guild: discord.Guild) -> tuple[float, int]:
        joined_at = getattr(getattr(guild, "me", None), "joined_at", None)
        if not isinstance(joined_at, datetime.datetime):
            joined_at = None
        timestamp = joined_at.timestamp() if joined_at is not None else 0.0
        return timestamp, int(getattr(guild, "id", 0))

    async def _enforce_capacity(self) -> None:
        """Evict at most the newest unexempt guild when over the cap.

        Existing guilds are snapshotted on the first pass after startup.  A
        periodic check must not unexpectedly evict a long-standing server;
        only a guild that joined after that baseline (or one whose join event
        was missed) is eligible.  Joining is still checked synchronously in
        ``on_guild_join``.
        """

        if not self.bot.is_new_bot:
            return
        guilds = [
            guild
            for guild in list(getattr(self.bot, "guilds", ()) or ())
            if not is_operational_guild(guild)
        ]
        for guild in guilds:
            self._is_capacity_exempt(guild)
        if not self._capacity_baseline_ready:
            self._capacity_baseline_guilds = {
                int(guild.id)
                for guild in guilds
                if int(guild.id) not in self._capacity_exempt_guilds
            }
            self._capacity_baseline_ready = True
            return

        candidates = [
            guild
            for guild in guilds
            if int(guild.id) not in self._capacity_baseline_guilds
            and int(guild.id) not in self._capacity_exempt_guilds
        ]
        if not candidates:
            return
        candidate = max(candidates, key=self._guild_join_sort_key)
        if await self._over_capacity(candidate):
            # A missed join event must not cost a trusted server its exemption.
            added_by = (
                await self.get_bot_adder(candidate) if self.bot.command_vips else None
            )
            if await self._trusted_join(candidate, added_by):
                self._capacity_exempt_guilds.add(candidate.id)
                return
            await self.guild_at_capacity(candidate)

    @staticmethod
    def _preferred_message_channel(
        guild: discord.Guild, normalize: Callable[[str], str] = str.casefold
    ) -> Messageable | None:
        channels = list(getattr(guild, "text_channels", ()) or ())
        if not channels:
            return None
        channel = discord.utils.find(
            lambda item: re.search(r"(general|main|chat|lounge)", normalize(item.name)),
            channels,
        )
        return channel or channels[0]

    async def get_bot_adder(self, guild: discord.Guild) -> int | None:
        """Identify the installer of the current membership, not a previous one."""
        me = guild.me
        bot_user = self.bot.user
        if me is None or bot_user is None:
            return None

        if me.guild_permissions.view_audit_log:
            joined_at = me.joined_at
            for attempt in range(4):
                try:
                    async for entry in guild.audit_logs(
                        limit=10, action=discord.AuditLogAction.bot_add
                    ):
                        if getattr(entry.target, "id", None) != bot_user.id:
                            continue
                        # The audit event can be posted after the join. Never
                        # walk back through older invites to find a VIP.
                        if joined_at is not None:
                            delay = (entry.created_at - joined_at).total_seconds()
                        else:
                            delay = (
                                discord.utils.utcnow() - entry.created_at
                            ).total_seconds()
                        if -2 <= delay <= 30 and entry.user_id is not None:
                            return entry.user_id
                        break
                except discord.HTTPException:
                    break
                if attempt < 3:
                    await asyncio.sleep(0.5)

        if me.guild_permissions.manage_guild:
            try:
                for integration in await guild.integrations():
                    if (
                        isinstance(integration, discord.BotIntegration)
                        and integration.application.id == self.bot.active_application_id
                        and integration.user is not None
                    ):
                        return integration.user.id
            except discord.HTTPException:
                pass
        return None

    async def post_guild(self, embed: discord.Embed, guild: discord.Guild):
        embed.add_field(
            name="Created", value=discord.utils.format_dt(guild.created_at, "d")
        )
        embed.add_field(
            name="Members",
            value=f"{guild.member_count:,} ({sum(m.bot for m in guild.members)} bots)",
        )

        embed.set_footer(
            text=f"Server ID: {guild.id}\nOwner ID: {guild.owner_id}"
        )

        embed.color = [discord.Colour.green(), discord.Colour.red()][
            sum(m.bot for m in guild.members) > sum(not m.bot for m in guild.members)
        ]

        channel = self.bot.get_channel(self.bot.config["ids"]["join_logs_id"])

        if not isinstance(channel, Messageable):
            raise commands.BadArgument("Join logs channel is not messageable.")

        await channel.send(embed=embed)

    async def guild_too_small(self, guild: discord.Guild):
        if guild.owner_id == self.bot.config["ids"]["owner_id"]:
            return

        people = sum(not m.bot for m in guild.members)
        self.bot.logger.info(
            "Leaving guild %s: %s non-bot members, minimum %s",
            guild.id, people, self.MIN_HUMAN_MEMBERS,
        )
        bot_id = self.bot.new_bot_id if self.bot.is_legacy_bot else self.bot.active_bot_id
        url = discord.utils.oauth_url(
            bot_id,
            permissions=self.bot.bot_permissions,
            scopes=("bot", "applications.commands"),
        )

        embed = discord.Embed(
            color=discord.Color.red(),
            title=f"Fishie requires at least {self.MIN_HUMAN_MEMBERS} members, excluding bots.",
            description=f"This server has {people}. You can invite me again once it qualifies.",
            timestamp=discord.utils.utcnow(),
        )
        embed.add_field(
            name="Links",
            inline=False,
            value=f"[Support Server](https://discord.gg/Fct5UGadcb)\n"
            f"[Invite Fishie]({url})",
        )

        channel = self._preferred_message_channel(guild, str.lower)
        if channel is not None:
            try:
                await channel.send(embed=embed)
            except discord.HTTPException:
                pass

        await guild.leave()

    async def guild_at_capacity(self, guild: discord.Guild) -> None:
        """Tell a newly joined replacement guild why it cannot be retained."""

        self.bot.logger.info(
            "Leaving guild '%s' (ID: %s): replacement bot capacity exceeds %s users",
            guild,
            guild.id,
            self.MAX_UNIQUE_USERS,
        )
        channel = self._preferred_message_channel(guild)
        if channel is not None:
            bot_id = self.bot.active_bot_id or int(self.bot.config["ids"]["bot_id"])
            url = discord.utils.oauth_url(
                bot_id,
                permissions=self.bot.bot_permissions,
                scopes=("bot", "applications.commands"),
            )
            embed = discord.Embed(
                color=discord.Colour.red(),
                title="Fishie is at capacity",
                timestamp=discord.utils.utcnow(),
                description=(
                    "I can't stay in this server right now. You can still use me in the support server."
                ),
            )
            embed.add_field(
                name="Links",
                value=(
                    "[Support Server](https://discord.gg/rM9u4MRFBE)\n"
                    f"[Invite Fishie]({url})"
                ),
            )
            try:
                await channel.send(
                    embed=embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass
        await guild.leave()

    @tasks.loop(hours=1.0)
    async def capacity_check_task(self) -> None:
        """Periodically enforce replacement capacity for newly joined guilds."""

        try:
            await self._enforce_capacity()
        except Exception:
            self.bot.logger.exception("Replacement bot capacity check failed")

    @capacity_check_task.before_loop
    async def before_capacity_check_task(self) -> None:
        await self.bot.wait_until_ready()

    async def _leave_for_replacement(self, guild: discord.Guild) -> None:
        if guild.id in self._legacy_handoff_left:
            return
        self._legacy_handoff_left.add(guild.id)
        try:
            await guild.leave()
        except discord.HTTPException:
            self._legacy_handoff_left.discard(guild.id)
            self.bot.logger.warning("Could not hand off guild %s", guild.id, exc_info=True)

    @commands.Cog.listener("on_member_join")
    async def on_replacement_bot_join(self, member: discord.Member) -> None:
        if self.bot.is_legacy_bot and member.id == self._handoff_target():
            await self._leave_for_replacement(member.guild)

    @commands.Cog.listener("on_ready")
    async def on_legacy_ready(self) -> None:
        # Repair missed joins on reconnect without fetching every guild.
        target = self._handoff_target() if self.bot.is_legacy_bot else None
        if target is None:
            return
        for guild in self.bot.guilds:
            if guild.get_member(target) is not None:
                await self._leave_for_replacement(guild)

    async def _initialize_guild_settings(self, guild_ids: list[int]) -> None:
        # Only seed new settings rows. An empty prefix list can be intentional.
        if self.bot.testing or not guild_ids:
            return
        rows = await self.bot.pool.fetch(
            """
            WITH new_guilds AS (
                INSERT INTO guild_settings (guild_id)
                SELECT id FROM unnest($1::bigint[]) AS guilds(id)
                WHERE NOT EXISTS (
                    SELECT 1 FROM privacy_deletions
                    WHERE scope = 'guild' AND subject_id = guilds.id AND full_account
                      AND restored_at IS NULL AND expires_at > now()
                )
                ON CONFLICT DO NOTHING RETURNING guild_id
            )
            INSERT INTO guild_prefixes (guild_id, prefix, time)
            SELECT guild_id, 'fish', now() FROM new_guilds
            ON CONFLICT DO NOTHING RETURNING guild_id
            """,
            guild_ids,
        )
        for row in rows:
            self.bot.db_cache.add_prefix(row["guild_id"], "fish")

    @commands.Cog.listener("on_ready")
    async def on_guild_settings_ready(self) -> None:
        # Covers guilds added while offline and older ones without settings.
        await self._initialize_guild_settings(
            [guild.id for guild in self.bot.guilds if not is_operational_guild(guild)]
        )

    @commands.Cog.listener("on_guild_join")
    async def on_guild_join(self, guild: discord.Guild):
        # Reconcile the retired application even in the operations guild.
        target = self._handoff_target()
        if (
            self.bot.is_legacy_bot
            and target is not None
            and await self._member_present_remotely(guild, target)
        ):
            await self._leave_for_replacement(guild)
            return
        if is_operational_guild(guild):
            return

        replacement_overlap = (
            self.bot.is_new_bot
            and target is not None
            and await self._member_present_remotely(guild, target)
        )
        added_by = await self.get_bot_adder(guild)
        if replacement_overlap or await self._trusted_join(guild, added_by):
            self._capacity_exempt_guilds.add(guild.id)
        elif self.bot.is_new_bot and await self._over_capacity(guild):
            await self.guild_at_capacity(guild)
            return
        elif (
            sum(not m.bot for m in guild.members) < self.MIN_HUMAN_MEMBERS
            and guild.id not in self.allowed_guilds
            and added_by not in self.allowed_adders
        ):
            await self.guild_too_small(guild)
            return

        await self._initialize_guild_settings([guild.id])

        embed = discord.Embed(title=guild.name, timestamp=discord.utils.utcnow())
        embed.set_author(
            name="Joined Guild",
            icon_url=guild.icon.url if guild.icon else None,
        )

        await self.post_guild(embed, guild)

        if not self.bot.db_cache.guild_tracking_enabled(guild.id, "joins"):
            return
        sql = """
        INSERT INTO guild_join_logs(guild_id, owner_id, added_by, time)
        VALUES($1, $2, $3, $4)
        """

        await self.bot.pool.execute(
            sql,
            guild.id,
            guild.owner_id,
            added_by,
            discord.utils.utcnow(),
        )

    @commands.Cog.listener("on_guild_remove")
    async def on_guild_remove(self, guild: discord.Guild):
        self._capacity_exempt_guilds.discard(guild.id)
        self._capacity_baseline_guilds.discard(guild.id)
        self._legacy_handoff_left.discard(guild.id)
        # The private operations guild owns review/upload/logging channels;
        # lifecycle automation (including custom-badge reconciliation) must
        # never run there.
        if is_operational_guild(guild):
            return
        # Only the replacement instance reconciles global custom-badge
        # ownership.  During hand-off the legacy process also receives a
        # guild-remove event, and letting it revoke from its stale emoji cache
        # could refund a badge that the replacement still serves.
        if self.bot.is_new_bot:
            try:
                # Purchased custom-emoji badges are global user records. If
                # the bot leaves this guild, re-check all visible emojis and
                # refund half the purchase price for badges whose emoji is no
                # longer accessible.
                badges = getattr(self.bot, "badges", None)
                revoke = getattr(badges, "revoke_unavailable_custom_badges", None)
                if revoke is not None:
                    await revoke({emoji.id for emoji in self.bot.emojis})
            except Exception:
                self.bot.logger.exception(
                    "Failed to reconcile custom badge emojis after leaving guild %s",
                    guild.id,
                )
        if sum(not m.bot for m in guild.members) < self.MIN_HUMAN_MEMBERS:
            return
        embed = discord.Embed(title=guild.name, timestamp=discord.utils.utcnow())
        embed.set_author(
            name="Left Guild",
            icon_url=guild.icon.url if guild.icon else None,
        )

        await self.post_guild(embed, guild)
