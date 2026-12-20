"""Join-to-create voice rooms. Discord owns channel settings; only managed IDs are persisted."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import suppress
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from core.handoff import is_legacy_instance
from extensions.context import Context
from utils.views import AuthorLayoutView

if TYPE_CHECKING:
    from core import Fishie

REASON = "Fishie VoiceMaster"
NO_PINGS = discord.AllowedMentions.none()


def _member(ctx: Context) -> discord.Member:
    if not isinstance(ctx.author, discord.Member):
        raise commands.NoPrivateMessage()
    return ctx.author


def _manager(user: discord.Member) -> None:
    if (
        not user.guild_permissions.manage_guild
        or not user.guild_permissions.manage_channels
    ):
        raise commands.BadArgument(
            "You need Manage Server and Manage Channels to configure VoiceMaster."
        )


def _safe_role(role: discord.Role) -> bool:
    # Joining an open room must never be a path to moderation privileges.
    allowed = discord.Permissions.text() | discord.Permissions.voice()
    allowed.update(
        manage_messages=False,
        manage_threads=False,
        mute_members=False,
        deafen_members=False,
        move_members=False,
        mention_everyone=False,
        manage_webhooks=False,
        priority_speaker=False,
        manage_channels=False,
        manage_roles=False,
    )
    allowed.view_channel = True
    return role.is_assignable() and role.permissions <= allowed


def _people(channel: discord.VoiceChannel) -> list[discord.Member]:
    return [member for member in channel.members if not member.bot]


class VoiceRooms(commands.Cog):
    bot: Fishie

    async def _load_rooms(self) -> None:
        self._room_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._hub_ids = {
            row["guild_id"]
            for row in await self.bot.pool.fetch(
                "SELECT guild_id FROM voice_hubs UNION SELECT guild_id FROM voice_role_grants"
            )
        }
        if is_legacy_instance(self.bot):
            self._hub_ids.clear()
        if self.bot.is_ready():
            await self.rooms_ready()

    async def _hub(self, guild: discord.Guild) -> Any:
        return await self.bot.pool.fetchrow(
            "SELECT * FROM voice_hubs WHERE guild_id=$1", guild.id
        )

    async def _room(
        self, user: discord.Member, *, owner: bool = True
    ) -> tuple[discord.VoiceChannel, int | None]:
        channel = user.voice.channel if user.voice else None
        if not isinstance(channel, discord.VoiceChannel):
            raise commands.BadArgument("Join a VoiceMaster room first.")
        row = await self.bot.pool.fetchrow(
            "SELECT owner_id FROM voice_rooms WHERE guild_id=$1 AND channel_id=$2",
            user.guild.id,
            channel.id,
        )
        if row is None:
            raise commands.BadArgument("This isn't a VoiceMaster room.")
        if owner and row["owner_id"] != user.id:
            raise commands.BadArgument("Only the room owner can do that.")
        return channel, row["owner_id"]

    async def _assign_role(
        self, member: discord.Member, role: discord.Role | None
    ) -> None:
        pool = self.bot.pool
        guild = member.guild
        if role and not _safe_role(role):
            role = None
        records = await pool.fetch(
            "SELECT role_id FROM voice_role_grants WHERE guild_id=$1 AND user_id=$2",
            guild.id,
            member.id,
        )
        for row in records:
            old = guild.get_role(row["role_id"])
            if old and old == role:
                continue
            if old:
                with suppress(discord.NotFound):
                    await member.remove_roles(old, reason=REASON)
            await pool.execute(
                "DELETE FROM voice_role_grants WHERE guild_id=$1 AND user_id=$2 AND role_id=$3",
                guild.id,
                member.id,
                row["role_id"],
            )
        if role and role not in member.roles:
            await member.add_roles(role, reason=REASON)
            try:
                await pool.execute(
                    "INSERT INTO voice_role_grants VALUES ($1,$2,$3) ON CONFLICT DO NOTHING",
                    guild.id,
                    member.id,
                    role.id,
                )
            except Exception:
                await member.remove_roles(role, reason=REASON)
                raise

    async def _remove_empty(self, guild: discord.Guild, channel_id: int) -> None:
        channel = guild.get_channel(channel_id)
        if isinstance(channel, discord.VoiceChannel):
            if _people(channel):
                return
            with suppress(discord.NotFound):
                await channel.delete(reason=REASON)
        await self.bot.pool.execute(
            "DELETE FROM voice_rooms WHERE guild_id=$1 AND channel_id=$2",
            guild.id,
            channel_id,
        )

    async def _new_room(self, member: discord.Member, hub: Any) -> None:
        guild = member.guild
        category = guild.get_channel(hub["category_id"])
        lobby = guild.get_channel(hub["lobby_id"])
        if not isinstance(category, discord.CategoryChannel) or not isinstance(
            lobby, discord.VoiceChannel
        ):
            return
        if not member.voice or member.voice.channel != lobby:
            return
        overwrites = lobby.overwrites
        overwrites[guild.me] = discord.PermissionOverwrite(
            view_channel=True, connect=True, speak=True
        )
        overwrites[member] = discord.PermissionOverwrite(
            view_channel=True, connect=True
        )
        room = await guild.create_voice_channel(
            f"{member.display_name}'s room",
            category=category,
            overwrites=overwrites,
            user_limit=lobby.user_limit,
            bitrate=lobby.bitrate,
            reason=REASON,
        )
        try:
            await self.bot.pool.execute(
                "INSERT INTO voice_rooms (guild_id,channel_id,owner_id) VALUES ($1,$2,$3)",
                guild.id,
                room.id,
                member.id,
            )
            if not member.voice or member.voice.channel != lobby:
                await self._remove_empty(guild, room.id)
                return
            await member.move_to(room, reason=REASON)
        except Exception:
            with suppress(discord.HTTPException):
                await room.delete(reason=REASON)
            await self.bot.pool.execute(
                "DELETE FROM voice_rooms WHERE channel_id=$1", room.id
            )
            raise

    async def _reconcile(self, guild: discord.Guild) -> None:
        if guild.unavailable:
            return
        hub = await self._hub(guild)
        role = guild.get_role(hub["role_id"]) if hub and hub["role_id"] else None
        members: dict[int, discord.Member] = {}
        for row in await self.bot.pool.fetch(
            "SELECT channel_id FROM voice_rooms WHERE guild_id=$1", guild.id
        ):
            channel = guild.get_channel(row["channel_id"])
            if isinstance(channel, discord.VoiceChannel) and _people(channel):
                members.update((m.id, m) for m in _people(channel))
            else:
                await self._remove_empty(guild, row["channel_id"])
        grants = await self.bot.pool.fetch(
            "SELECT DISTINCT user_id FROM voice_role_grants WHERE guild_id=$1", guild.id
        )
        for record in grants:
            uid = record["user_id"]
            if uid in members:
                continue
            member = guild.get_member(uid)
            if member is None:
                try:
                    member = await guild.fetch_member(uid)
                except discord.NotFound:
                    await self.bot.pool.execute(
                        "DELETE FROM voice_role_grants WHERE guild_id=$1 AND user_id=$2",
                        guild.id,
                        uid,
                    )
                    continue
            await self._assign_role(member, None)
        for member in members.values():
            await self._assign_role(member, role)
        lobby = guild.get_channel(hub["lobby_id"]) if hub else None
        if isinstance(lobby, discord.VoiceChannel):
            for member in _people(lobby):
                await self._new_room(member, hub)
        if not hub:
            self._hub_ids.discard(guild.id)

    @commands.Cog.listener("on_ready")
    async def rooms_ready(self) -> None:
        for guild_id in tuple(self._hub_ids):
            guild = self.bot.get_guild(guild_id)
            if guild:
                try:
                    await self.rooms_available(guild)
                except discord.HTTPException:
                    self.bot.logger.warning(
                        "VoiceMaster reconciliation failed in %s",
                        guild_id,
                        exc_info=True,
                    )

    @commands.Cog.listener("on_guild_available")
    async def rooms_available(self, guild: discord.Guild) -> None:
        if guild.id in self._hub_ids and self.bot.is_ready():
            async with self._room_locks[guild.id]:
                await self._reconcile(guild)

    @commands.Cog.listener("on_guild_channel_delete")
    async def room_deleted(self, channel: discord.abc.GuildChannel) -> None:
        guild = channel.guild
        if guild.id in self._hub_ids and isinstance(channel, discord.VoiceChannel):
            async with self._room_locks[guild.id]:
                if await self.bot.pool.fetchval(
                    "DELETE FROM voice_rooms WHERE guild_id=$1 AND channel_id=$2 RETURNING true",
                    guild.id,
                    channel.id,
                ):
                    await self._reconcile(guild)

    @commands.Cog.listener("on_voice_state_update")
    async def rooms_changed(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        guild = member.guild
        if (
            member.bot
            or before.channel == after.channel
            or guild.id not in self._hub_ids
        ):
            return
        async with self._room_locks[guild.id]:
            hub = await self._hub(guild)
            if not hub:
                return
            current = member.voice.channel if member.voice else None
            previous = before.channel
            ids = [ch.id for ch in (current, previous) if ch]
            managed = {
                r["channel_id"]
                for r in await self.bot.pool.fetch(
                    "SELECT channel_id FROM voice_rooms WHERE guild_id=$1 AND channel_id=ANY($2::bigint[])",
                    guild.id,
                    ids,
                )
            }
            if managed:
                role = (
                    guild.get_role(hub["role_id"])
                    if hub["role_id"] and current and current.id in managed
                    else None
                )
                try:
                    await self._assign_role(member, role)
                except discord.HTTPException:
                    # Keep failed revocations for reconciliation; never skip room cleanup.
                    self.bot.logger.warning(
                        "VoiceMaster role change failed in %s", guild.id, exc_info=True
                    )
            if previous and previous.id in managed:
                await self._remove_empty(guild, previous.id)
            if current and current.id == hub["lobby_id"] and after.channel == current:
                await self._new_room(member, hub)

    @commands.hybrid_group(name="voicemaster", aliases=("vm",))
    @commands.guild_only()
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def voicemaster(self, ctx: Context) -> None:
        """Create and manage temporary voice channels."""
        user = _member(ctx)
        hub = await self._hub(user.guild)
        if not hub:
            await ctx.send("VoiceMaster isn't set up here.")
        elif (
            user.voice
            and user.voice.channel
            and await self.bot.pool.fetchval(
                "SELECT true FROM voice_rooms WHERE channel_id=$1",
                user.voice.channel.id,
            )
        ):
            await self._room_info(ctx, False)
        else:
            await ctx.send(f"Join <#{hub['lobby_id']}> to create a room.")

    @voicemaster.command(name="setup")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    @commands.bot_has_guild_permissions(
        manage_channels=True, manage_roles=True, move_members=True
    )
    async def room_setup(self, ctx: Context) -> None:
        """Create the VoiceMaster category and join-to-create lobby."""
        guild = _member(ctx).guild
        await ctx.defer()
        async with self._room_locks[guild.id]:
            if await self._hub(guild):
                raise commands.BadArgument("VoiceMaster is already set up.")
            category = await guild.create_category("VoiceMaster", reason=REASON)
            lobby = None
            try:
                lobby = await guild.create_voice_channel(
                    "Join to create", category=category, reason=REASON
                )
                await self.bot.pool.execute(
                    "INSERT INTO voice_hubs(guild_id,category_id,lobby_id) VALUES ($1,$2,$3)",
                    guild.id,
                    category.id,
                    lobby.id,
                )
                self._hub_ids.add(guild.id)
            except Exception:
                if lobby:
                    await lobby.delete(reason=REASON)
                await category.delete(reason=REASON)
                raise
        await ctx.send(f"Join {lobby.mention} to create a room.")

    @voicemaster.command(name="reset")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    async def room_reset(self, ctx: Context) -> None:
        """Remove VoiceMaster rooms, the lobby and server configuration after confirmation."""
        user = _member(ctx)
        guild = user.guild
        hub = await self._hub(guild)
        if not hub:
            raise commands.BadArgument("VoiceMaster isn't set up here.")
        if not await ctx.prompt(
            "Remove all VoiceMaster rooms, including occupied rooms, and reset the setup?"
        ):
            return
        async with self._room_locks[guild.id]:
            _manager(user)
            if await self._hub(guild) != hub:
                raise commands.BadArgument("The setup changed. Run reset again.")
            rows = await self.bot.pool.fetch(
                "SELECT channel_id FROM voice_rooms WHERE guild_id=$1", guild.id
            )
            ids = {row["channel_id"] for row in rows} | {hub["lobby_id"]}
            for cid in ids:
                channel = guild.get_channel(cid)
                if isinstance(channel, discord.VoiceChannel):
                    with suppress(discord.NotFound):
                        await channel.delete(reason=REASON)
            category = guild.get_channel(hub["category_id"])
            if isinstance(category, discord.CategoryChannel) and all(
                ch.id in ids for ch in category.channels
            ):
                await category.delete(reason=REASON)
            await self.bot.pool.execute(
                "DELETE FROM voice_hubs WHERE guild_id=$1", guild.id
            )
            await self._reconcile(guild)
        await ctx.send("VoiceMaster has been reset.")

    @voicemaster.command(name="role", ignore_extra=False)
    @commands.guild_only()
    @commands.has_guild_permissions(
        manage_guild=True, manage_roles=True, manage_channels=True
    )
    @app_commands.describe(
        role="Non-moderator role to grant in VoiceMaster rooms. Leave blank to disable."
    )
    async def room_role(self, ctx: Context, role: discord.Role | None = None) -> None:
        """Give people a temporary server role while in any managed room."""
        user = _member(ctx)
        guild = user.guild
        if role and (
            role.guild != guild
            or not _safe_role(role)
            or user.id != guild.owner_id
            and role >= user.top_role
        ):
            raise commands.BadArgument(
                "Choose a non-privileged role below both of our highest roles."
            )
        await ctx.defer()
        async with self._room_locks[guild.id]:
            if not await self.bot.pool.fetchval(
                "UPDATE voice_hubs SET role_id=$2 WHERE guild_id=$1 RETURNING true",
                guild.id,
                role.id if role else None,
            ):
                raise commands.BadArgument("Run voicemaster setup first.")
            await self._reconcile(guild)
        await ctx.send(
            f"Temporary role: {role.mention if role else 'off'}.",
            allowed_mentions=NO_PINGS,
        )

    async def _switch(
        self, user: discord.Member, key: str, enabled: bool | None
    ) -> str:
        channel, perms = await self._change_access(user, key, enabled)
        labels = {
            "connect": ("Locked", "Unlocked"),
            "view_channel": ("Hidden", "Visible"),
            "speak": ("Music only", "Speaking enabled"),
        }
        return (
            f"{channel.mention} · **{labels[key][getattr(perms, key) is not False]}**"
        )

    async def _change_access(
        self,
        user: discord.Member,
        key: str,
        enabled: bool | None,
        expected: int | None = None,
    ) -> tuple[discord.VoiceChannel, discord.PermissionOverwrite]:
        async with self._room_locks[user.guild.id]:
            channel, _ = await self._room(user)
            if expected is not None and channel.id != expected:
                raise commands.BadArgument("This panel belongs to another room.")
            default = channel.guild.default_role
            perms = channel.overwrites_for(default)
            if enabled is None:
                enabled = getattr(perms, key) is not False
            setattr(perms, key, False if enabled else None)
            await channel.set_permissions(
                default, overwrite=None if perms.is_empty() else perms, reason=REASON
            )
            return channel, perms

    @voicemaster.command(name="lock")
    @commands.guild_only()
    async def room_lock(self, ctx: Context) -> None:
        """Lock your room to new arrivals."""
        await ctx.send(await self._switch(_member(ctx), "connect", True))

    @voicemaster.command(name="unlock")
    @commands.guild_only()
    async def room_unlock(self, ctx: Context) -> None:
        """Unlock your voice room."""
        await ctx.send(await self._switch(_member(ctx), "connect", False))

    @voicemaster.command(name="ghost")
    @commands.guild_only()
    async def room_ghost(self, ctx: Context) -> None:
        """Hide your room from the server."""
        await ctx.send(await self._switch(_member(ctx), "view_channel", True))

    @voicemaster.command(name="unghost")
    @commands.guild_only()
    async def room_unghost(self, ctx: Context) -> None:
        """Make your room visible again."""
        await ctx.send(await self._switch(_member(ctx), "view_channel", False))

    @voicemaster.command(name="music")
    @commands.guild_only()
    async def room_music(self, ctx: Context) -> None:
        """Toggle music only: silence normal members while Fishie plays."""
        await ctx.send(await self._switch(_member(ctx), "speak", None))

    @voicemaster.command(name="name")
    @commands.guild_only()
    @app_commands.describe(name="New room name, up to 100 characters")
    async def room_name(self, ctx: Context, *, name: str) -> None:
        """Rename your temporary voice room."""
        channel, _ = await self._room(_member(ctx))
        if not 1 <= len(name.strip()) <= 100:
            raise commands.BadArgument("Use a name between 1 and 100 characters.")
        await ctx.defer()
        await channel.edit(name=name.strip(), reason=REASON)
        await ctx.send(f"Renamed {channel.mention}.")

    @voicemaster.command(name="status")
    @commands.guild_only()
    @app_commands.describe(
        status="Voice status, up to 500 characters. Leave blank to clear."
    )
    async def room_status(self, ctx: Context, *, status: str = "") -> None:
        """Set or clear your voice channel's status."""
        channel, _ = await self._room(_member(ctx))
        if len(status) > 500:
            raise commands.BadArgument("Use a status up to 500 characters.")
        await channel.edit(status=status.strip() or None, reason=REASON)
        await ctx.send(
            f"{'Updated' if status else 'Cleared'} the status for {channel.mention}."
        )

    @voicemaster.command(name="limit")
    @commands.guild_only()
    @app_commands.describe(limit="Maximum members (1–99), or 0 for no limit")
    async def room_limit(self, ctx: Context, limit: commands.Range[int, 0, 99]) -> None:
        """Change the number of people allowed in your room."""
        channel, _ = await self._room(_member(ctx))
        await channel.edit(user_limit=limit, reason=REASON)
        await ctx.send(f"{channel.mention} · Limit: **{limit or 'Unlimited'}**")

    @voicemaster.command(name="bitrate")
    @commands.guild_only()
    @app_commands.describe(kbps="Audio bitrate in kbps, from 8 to the server's maximum")
    async def room_bitrate(self, ctx: Context, kbps: int) -> None:
        """Set the audio bitrate for your room."""
        channel, _ = await self._room(_member(ctx))
        maximum = int(channel.guild.bitrate_limit / 1000)
        if not 8 <= kbps <= maximum:
            raise commands.BadArgument(f"Choose a bitrate from 8 to {maximum} kbps.")
        await channel.edit(bitrate=kbps * 1000, reason=REASON)
        await ctx.send(f"{channel.mention} · **{kbps} kbps**")

    async def _access(
        self, ctx: Context, target: discord.Member | discord.Role, allow: bool
    ) -> None:
        user = _member(ctx)
        guild = user.guild
        await ctx.defer()
        async with self._room_locks[guild.id]:
            channel, _ = await self._room(user)
            if target.guild != guild or target in (guild.default_role, user, guild.me):
                raise commands.BadArgument("Choose another member or a specific role.")
            if (
                not allow
                and isinstance(target, discord.Member)
                and target.guild_permissions.move_members
            ):
                raise commands.BadArgument("You cannot reject a voice moderator.")
            overwrite = channel.overwrites_for(target)
            overwrite.connect = allow
            overwrite.view_channel = True if allow else None
            await channel.set_permissions(target, overwrite=overwrite, reason=REASON)
            if not allow:
                for member in _people(channel):
                    if (
                        (member == target or target in member.roles)
                        and member != user
                        and not member.guild_permissions.move_members
                    ):
                        if member.voice and member.voice.channel == channel:
                            await member.move_to(None, reason=REASON)
        await ctx.send(
            f"{'Permitted' if allow else 'Rejected'} {target.mention} in {channel.mention}.",
            allowed_mentions=NO_PINGS,
        )

    @voicemaster.command(name="permit")
    @commands.guild_only()
    @app_commands.describe(target="Member or role to allow into this room")
    async def room_permit(
        self, ctx: Context, target: discord.Member | discord.Role
    ) -> None:
        """Let a member or role see and join your room."""
        await self._access(ctx, target, True)

    @voicemaster.command(name="reject")
    @commands.guild_only()
    @app_commands.describe(target="Member or role to deny access to this room")
    async def room_reject(
        self, ctx: Context, target: discord.Member | discord.Role
    ) -> None:
        """Prevent a member or role from joining your room."""
        await self._access(ctx, target, False)

    async def _change_owner(self, ctx: Context, target: discord.Member | None) -> None:
        user = _member(ctx)
        async with self._room_locks[user.guild.id]:
            channel, owner_id = await self._room(user, owner=target is not None)
            if not target:
                if any(m.id == owner_id for m in channel.members):
                    raise commands.BadArgument("The owner is still in this room.")
                target = user
            if target.bot or target not in channel.members or target.id == owner_id:
                raise commands.BadArgument("Choose another person in your room.")
            overwrites = channel.overwrites
            old = user.guild.get_member(owner_id) if owner_id else None
            if old and old in overwrites:
                overwrites[old].update(connect=None, view_channel=None)
                if overwrites[old].is_empty():
                    del overwrites[old]
            overwrites.setdefault(target, discord.PermissionOverwrite()).update(
                connect=True, view_channel=True
            )
            await channel.edit(overwrites=overwrites, reason=REASON)
            await self.bot.pool.execute(
                "UPDATE voice_rooms SET owner_id=$1 WHERE channel_id=$2",
                target.id,
                channel.id,
            )
        await ctx.send(
            f"{target.mention} now owns {channel.mention}.", allowed_mentions=NO_PINGS
        )

    @voicemaster.command(name="claim")
    @commands.guild_only()
    async def room_claim(self, ctx: Context) -> None:
        """Claim this room after the previous owner leaves."""
        await self._change_owner(ctx, None)

    @voicemaster.command(name="transfer")
    @commands.guild_only()
    @app_commands.describe(member="New owner, currently in this room")
    async def room_transfer(self, ctx: Context, member: discord.Member) -> None:
        """Pass ownership to another member of your room."""
        await self._change_owner(ctx, member)

    async def _room_info(self, ctx: Context, edit: bool) -> None:
        channel, owner = await self._room(_member(ctx), owner=edit)
        view = RoomPanel(ctx, self, channel, owner=owner, editable=edit)
        view.message = await ctx.send(view=view, allowed_mentions=NO_PINGS)

    @voicemaster.command(name="info")
    @commands.guild_only()
    async def room_info(self, ctx: Context) -> None:
        """Show the current room's owner and settings."""
        await self._room_info(ctx, False)

    @voicemaster.command(name="config")
    @commands.guild_only()
    async def room_config(self, ctx: Context) -> None:
        """Manage your voice room."""
        await self._room_info(ctx, True)

    @voicemaster.command(name="menu")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True, manage_channels=True)
    async def room_menu(self, ctx: Context) -> None:
        """Manage the lobby and default room settings."""
        guild = _member(ctx).guild
        hub = await self._hub(guild)
        lobby = guild.get_channel(hub["lobby_id"]) if hub else None
        if not isinstance(lobby, discord.VoiceChannel):
            raise commands.BadArgument(
                "The VoiceMaster lobby is missing."
                if hub
                else "Run `voicemaster setup` first."
            )
        view = RoomPanel(ctx, self, lobby, server=True, role_id=hub["role_id"])
        view.message = await ctx.send(view=view, allowed_mentions=NO_PINGS)


class RoomPanel(AuthorLayoutView):
    def __init__(
        self,
        ctx: Context,
        cog: VoiceRooms,
        channel: discord.VoiceChannel,
        *,
        owner: int | None = None,
        editable: bool = True,
        server: bool = False,
        role_id: int | None = None,
    ):
        super().__init__(ctx, timeout=180)
        self.cog, self.channel, self.user = cog, channel, _member(ctx)
        self.server, self.owner, self.editable, self.role_id = (
            server,
            owner,
            editable,
            role_id,
        )
        self.render(channel.overwrites_for(channel.guild.default_role))

    def render(self, permissions: discord.PermissionOverwrite) -> None:
        self.clear_items()
        channel = self.channel
        row = discord.ui.ActionRow()
        limit = channel.user_limit or "Unlimited"
        quality = f"{channel.bitrate // 1000} kbps"
        if self.server:
            role = channel.guild.get_role(self.role_id) if self.role_id else None
            body = (
                f"## VoiceMaster\nLobby: {channel.mention} · {quality} · {limit}\n"
                f"Join role: {role.mention if role else 'None'}"
            )
            edit = discord.ui.Button(label="Edit defaults")
            edit.callback = self.edit
            row.add_item(edit)
        else:
            body = (
                f"## {discord.utils.escape_markdown(channel.name)}\n"
                f"Owner: {f'<@{self.owner}>' if self.owner else 'Unclaimed'}\n"
                f"{len(channel.members)}/{channel.user_limit or '∞'} members · {quality}"
            )
            enabled = []
            for key, off, on, label in (
                ("connect", "Lock", "Unlock", "Locked"),
                ("view_channel", "Hide", "Show", "Hidden"),
                ("speak", "Music only", "Music only", "Music only"),
            ):
                active = getattr(permissions, key) is False
                if active:
                    enabled.append(label)
                button = discord.ui.Button(
                    label=on if active else off,
                    custom_id=f"room:{key}",
                    style=discord.ButtonStyle.primary
                    if active
                    else discord.ButtonStyle.secondary,
                )
                button.callback = self.toggle
                row.add_item(button)
            if enabled:
                body += " · " + " · ".join(enabled)
        card = discord.ui.Container(
            discord.ui.TextDisplay(body), accent_color=self.ctx.embedcolor
        )
        if self.editable:
            card.add_item(discord.ui.Separator())
            card.add_item(row)
        self.add_item(card)

    async def toggle(self, interaction: discord.Interaction) -> None:
        key = str((interaction.data or {}).get("custom_id", "")).split(":")[-1]
        if key not in {"connect", "view_channel", "speak"} or not isinstance(
            interaction.user, discord.Member
        ):
            return
        await interaction.response.defer()
        try:
            channel, perms = await self.cog._change_access(
                interaction.user, key, None, self.channel.id
            )
            self.channel = channel
            self.render(perms)
            await interaction.edit_original_response(
                view=self, allowed_mentions=NO_PINGS
            )
        except commands.BadArgument as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send("Couldn't update the room.", ephemeral=True)

    async def edit(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(LobbySettings(self))


class LobbySettings(discord.ui.Modal, title="VoiceMaster defaults"):
    name = discord.ui.TextInput(label="Create channel name", max_length=100)
    limit = discord.ui.TextInput(label="Member limit (0–99)", max_length=2)
    bitrate = discord.ui.TextInput(label="Bitrate (kbps)", max_length=4)

    def __init__(self, view: RoomPanel):
        super().__init__()
        self.view = view
        self.name.default = view.channel.name
        self.limit.default = str(view.channel.user_limit)
        self.bitrate.default = str(view.channel.bitrate // 1000)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        user = interaction.user
        lobby = self.view.channel
        if not isinstance(user, discord.Member) or user != self.view.user:
            return
        await interaction.response.defer()
        try:
            _manager(user)
            hub = await self.view.cog._hub(user.guild)
            if not hub or hub["lobby_id"] != lobby.id:
                raise commands.BadArgument("This menu is out of date.")
            limit = int(self.limit.value)
            bitrate = int(self.bitrate.value) * 1000
            name = self.name.value.strip()
            if (
                not name
                or not 0 <= limit <= 99
                or not 8000 <= bitrate <= user.guild.bitrate_limit
            ):
                raise ValueError
            updated = await lobby.edit(
                name=name, user_limit=limit, bitrate=bitrate, reason=REASON
            )
            self.view.channel = updated or lobby
            self.view.role_id = hub["role_id"]
            self.view.render(lobby.overwrites_for(user.guild.default_role))
            await interaction.edit_original_response(
                view=self.view, allowed_mentions=NO_PINGS
            )
            return
        except ValueError:
            message = f"Enter a name, a limit from 0 to 99 and a bitrate from 8 to {int(user.guild.bitrate_limit / 1000)} kbps."
        except commands.BadArgument as exc:
            message = str(exc)
        except discord.HTTPException:
            message = "Could not edit the lobby. Check my permissions and try again."
        await interaction.followup.send(message, ephemeral=True)
