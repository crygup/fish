from __future__ import annotations

import asyncio
import datetime
import re
import shlex
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import time as time_utils
from utils.formats import plural
from utils.views import AuthorView

if TYPE_CHECKING:
    from extensions.context import GuildContext


MassTarget = discord.Member | discord.User

_STATUS_FLAGS = ("online", "offline", "dnd", "idle")
_MEMBER_FLAGS = (
    "joined",
    "display_contains",
    "nick_contains",
    "role",
    "noroles",
    "timedout",
    *_STATUS_FLAGS,
)

MASS_ACTION_PERMISSIONS: dict[str, str] = {
    "ban": "ban_members",
    "unban": "ban_members",
    "nick": "manage_nicknames",
    "unnick": "manage_nicknames",
    "kick": "kick_members",
}

MASS_USAGE = "[filters]"
MASS_UNBAN_FLAGS = (
    "-users  Mentions or IDs, separated by spaces",
    "-username_contains  Part of a username",
    "-created  Account age, e.g. 7d or less",
    "-bot/-bots  Bots only",
    "-nopfp/-no_pfp  No profile picture",
    "-before/-after  User IDs below or above this ID",
    "-count  Maximum matches",
)
MASS_FLAGS = MASS_UNBAN_FLAGS + (
    "-joined  Joined recently, e.g. 7d",
    "-display_contains  Part of a display name",
    "-nick_contains  Part of a nickname",
    "-role / -noroles  Has a role you specify, or no roles",
    "-timedout  Timed out",
    "-online / -offline / -dnd / -idle  Status",
)


def _member_can_manage_mass(
    guild: discord.Guild,
    author: discord.Member,
    config: object | None,
) -> bool:
    if not isinstance(author, discord.Member):
        return False
    if author.id == guild.owner_id:
        return True

    protection_role_id = getattr(config, "protection_role_id", None)
    if protection_role_id is not None and author.get_role(protection_role_id):
        return True

    me = guild.me
    return bool(
        me is not None
        and author.guild_permissions.administrator
        and author.top_role > me.top_role
    )


def _can_manage_mass(ctx: GuildContext, author: discord.Member | None = None) -> bool:
    guild = ctx.guild
    if author is None:
        author = ctx.author
    if guild is None or not isinstance(author, discord.Member):
        return False
    configs = getattr(ctx.cog, "_protection_configs", {})
    config = configs.get(guild.id) if isinstance(configs, dict) else None
    return _member_can_manage_mass(guild, author, config)


async def _mass_manager_check(ctx: GuildContext) -> bool:
    if _can_manage_mass(ctx):
        return True
    raise commands.CheckFailure(
        "You must be the server owner, have the protection role, or have "
        "Administrator with a role above Fishie to use mass commands."
    )


async def _mass_app_manager_check(interaction: discord.Interaction) -> bool:
    guild = interaction.guild
    member = interaction.user
    if guild is not None and isinstance(member, discord.Member):
        get_cog = getattr(interaction.client, "get_cog", None)
        cog = get_cog("Moderation") if callable(get_cog) else None
        configs = getattr(cog, "_protection_configs", {})
        config = configs.get(guild.id) if isinstance(configs, dict) else None
        if _member_can_manage_mass(guild, member, config):
            return True
    raise app_commands.CheckFailure(
        "You must be the server owner, have the protection role, or have "
        "Administrator with a role above Fishie to use mass commands."
    )


class MassFlags(commands.FlagConverter, delimiter=" ", prefix="-"):
    """Filters shared by the mass moderation commands."""

    bot: bool = commands.flag(
        default=False, description="Bots only.", aliases=["bots"]
    )
    created: str | None = commands.flag(
        default=None,
        description="Accounts created in the last 7d, 24h, etc.",
    )
    joined: str | None = commands.flag(
        default=None,
        description="Members who joined in the last 7d, 24h, etc.",
    )
    nopfp: bool = commands.flag(
        default=False,
        description="Users without a profile picture.",
        aliases=["no_pfp"],
    )
    username_contains: str | None = commands.flag(
        default=None, description="Match part of a username."
    )
    display_contains: str | None = commands.flag(
        default=None, description="Match part of a display name."
    )
    nick_contains: str | None = commands.flag(
        default=None, description="Match part of a server nickname."
    )
    count: int | None = commands.flag(
        default=None, description="Maximum number of matches."
    )
    role: discord.Role | None = commands.flag(
        default=None, description="Members with this role."
    )
    noroles: bool = commands.flag(
        default=False, description="Members with no extra roles."
    )
    timedout: bool = commands.flag(
        default=False, description="Members who are timed out."
    )
    online: bool = commands.flag(
        default=False, description="Online members."
    )
    offline: bool = commands.flag(
        default=False, description="Offline members."
    )
    dnd: bool = commands.flag(
        default=False, description="Members on Do Not Disturb."
    )
    idle: bool = commands.flag(
        default=False, description="Idle members."
    )
    before: int | None = commands.flag(
        default=None, description="User IDs below this ID."
    )
    after: int | None = commands.flag(
        default=None, description="User IDs above this ID."
    )
    users: str | None = commands.flag(
        default=None,
        description="User mentions or IDs, separated by spaces.",
    )

    @classmethod
    def parse_flags(cls, argument: str, *, ignore_extra: bool = True):
        # FlagConverter normally expects a value after boolean flags. Move bare
        # booleans to the end so `-bot -online` works naturally in text commands.
        boolean_flags = "bot|bots|nopfp|no_pfp|noroles|timedout|" + "|".join(_STATUS_FLAGS)
        bare_boolean = (
            rf"(?<!\S)--?(?P<flag>{boolean_flags})" rf"(?=\s*(?:--?\w+(?=\s|$)|$))"
        )
        bare_flags = re.findall(bare_boolean, argument, flags=re.IGNORECASE)
        if bare_flags:
            argument = re.sub(bare_boolean, "", argument, flags=re.IGNORECASE).strip()
            argument = " ".join(
                part
                for part in (argument, *(f"-{flag} true" for flag in bare_flags))
                if part
            )

        parsed = super().parse_flags(argument, ignore_extra=ignore_extra)
        return {
            name: [value.strip() for value in values] for name, values in parsed.items()
        }


@dataclass(slots=True, frozen=True)
class MassFilters:
    flags: MassFlags
    created_age: float | None
    joined_age: float | None
    selected_user_ids: set[int] | None
    statuses: set[discord.Status]


@dataclass(slots=True, frozen=True)
class MassPreview:
    user_id: int
    joined_at: datetime.datetime | None = None
    previous_nick: str | None = None
    ban_reason: str | None = None


@dataclass(slots=True, frozen=True)
class MassChange:
    preview: MassPreview
    reason: str
    applied_nick: str | None


def _mass_reason(ctx: GuildContext, action: str, *, undo: bool = False) -> str:
    suffix = " undo" if undo else ""
    if not undo and action in {"ban", "unban"}:
        suffix = f" [{uuid4().hex}]"
    return (f"Mass {action}{suffix} automated by {ctx.author} (ID: {ctx.author.id})")[
        :512
    ]


class MassOperationView(AuthorView):
    """Controls for a running mass action and its reversible changes."""

    def __init__(
        self,
        cog: Mass,
        ctx: GuildContext,
        action: str,
        changes: list[MassChange],
    ) -> None:
        super().__init__(ctx=ctx, timeout=600)
        self.cog = cog
        self.action = action
        self.changes = changes
        self.running = True
        self.cancel_requested = asyncio.Event()
        self.undo_lock = asyncio.Lock()
        if action == "kick":
            self.undo_button.disabled = True

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.danger)
    async def cancel_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if not self.running:
            await interaction.response.send_message(
                "This mass action has already finished.", ephemeral=True
            )
            return
        self.cancel_requested.set()
        self.cancel_button.disabled = True
        await interaction.response.edit_message(view=self)

    @discord.ui.button(label="Undo", style=discord.ButtonStyle.secondary)
    async def undo_button(
        self, interaction: discord.Interaction, _button: discord.ui.Button
    ) -> None:
        if self.running:
            await interaction.response.send_message(
                "Wait for the action to finish before undoing it.",
                ephemeral=True,
            )
            return
        if not self.changes:
            await interaction.response.send_message("Nothing to undo.", ephemeral=True)
            return

        async with self.undo_lock:
            if self.undo_button.disabled:
                await interaction.response.send_message(
                    "This action has already been undone.", ephemeral=True
                )
                return
            ctx = cast("GuildContext", self.ctx)
            try:
                self.cog._ensure_mass_permissions(ctx, self.action, current=True)
            except commands.CheckFailure:
                await interaction.response.send_message(
                    "I could not verify current permissions to undo this action.",
                    ephemeral=True,
                )
                return
            self.undo_button.disabled = True
            await interaction.response.edit_message(view=self)
            succeeded, failed = await self.cog._undo_mass_changes(
                ctx, self.action, self.changes
            )
            skipped = len(self.changes) - succeeded - failed
            if self.message:
                await self.message.edit(
                    content=(
                        f"Undo complete: **{succeeded:,}** restored"
                        + (f", **{failed:,}** failed" if failed else "")
                        + (f", **{skipped:,}** skipped" if skipped else "")
                        + "."
                    ),
                    view=self,
                )

    async def on_timeout(self) -> None:
        if self.running:
            self.cancel_requested.set()
        self.cancel_button.disabled = True
        self.undo_button.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class Mass(Cog):
    """Bulk moderation commands with a confirmation and reversible operation view."""

    @staticmethod
    def _ensure_mass_permissions(
        ctx: GuildContext, action: str, *, current: bool = False
    ) -> discord.Member:
        """Recheck the trusted mass-command boundary and bot permissions.

        The decorators protect normal text and application invocations. This
        runtime check is kept as a second layer because mass operations are
        destructive and can also be reached through shared command helpers.
        """
        guild = ctx.guild
        if guild is None:
            raise commands.NoPrivateMessage()
        if current and (
            guild.unavailable
            or not ctx.bot.is_ready()
            or ctx.bot.get_guild(guild.id) is not guild
            or ctx.bot.get_cog("Moderation") is not ctx.cog
        ):
            raise commands.CheckFailure("I cannot verify current server permissions.")
        author = guild.get_member(ctx.author.id) if current else ctx.author
        if author is None or not _can_manage_mass(ctx, author):
            raise commands.CheckFailure(
                "You must be the server owner, have the protection role, or have "
                "Administrator with a role above Fishie to use mass commands."
            )

        required = MASS_ACTION_PERMISSIONS[action]
        me = guild.me
        bot_permissions = me.guild_permissions if me is not None else None
        if bot_permissions is None or not getattr(bot_permissions, required):
            raise commands.BotMissingPermissions([required])
        return author

    @staticmethod
    def _member_is_manageable(actor: discord.Member, member: discord.Member) -> bool:
        """Return whether both the invoker and bot may act on ``member``."""
        guild = actor.guild
        me = guild.me
        if me is None:
            return False

        if member.id in {actor.id, me.id, guild.owner_id}:
            return False
        if member.top_role >= me.top_role:
            return False
        if actor.id != guild.owner_id and member.top_role >= actor.top_role:
            return False
        return True

    async def _parse_age_limit(self, value: str | None) -> float | None:
        if not value:
            return None
        now = discord.utils.utcnow()
        try:
            target = time_utils.ShortTime(value, now=now).dt
        except (commands.BadArgument, ValueError, TypeError) as error:
            raise commands.BadArgument(
                f"Invalid duration `{value}`. Try values such as `30m`, `7d`, or `2w`."
            ) from error
        seconds = (target - now).total_seconds()
        if seconds <= 0:
            raise commands.BadArgument("Use a duration greater than zero.")
        return seconds

    @staticmethod
    def _has_profile_picture(target: MassTarget) -> bool:
        return bool(
            getattr(target, "avatar", None) is not None
            or getattr(target, "guild_avatar", None) is not None
        )

    async def _validate_flags(
        self,
        ctx: GuildContext,
        flags: MassFlags,
        action: str,
    ) -> MassFilters:
        if flags.count is not None and flags.count < 1:
            raise commands.BadArgument("`-count` must be at least 1.")
        if flags.role is not None and flags.role.guild.id != ctx.guild.id:
            raise commands.BadArgument("The `-role` must belong to this server.")
        if action == "unban":
            unsupported = [name for name in _MEMBER_FLAGS if getattr(flags, name)]
            if unsupported:
                names = ", ".join(f"`-{name}`" for name in unsupported)
                raise commands.BadArgument(f"Mass unban doesn't support {names}.")
        statuses = {
            discord.Status(name) for name in _STATUS_FLAGS if getattr(flags, name)
        }
        if statuses and not ctx.bot.intents.presences:
            raise commands.BadArgument(
                "Status filters need live Discord presence data."
            )
        return MassFilters(
            flags,
            await self._parse_age_limit(flags.created),
            await self._parse_age_limit(flags.joined),
            await self._resolve_user_filter(ctx, flags.users),
            statuses,
        )

    def _matches(self, target: MassTarget, filters: MassFilters) -> bool:
        flags = filters.flags
        now = discord.utils.utcnow()
        if (
            filters.selected_user_ids is not None
            and target.id not in filters.selected_user_ids
        ):
            return False
        if flags.bot and not target.bot:
            return False
        if flags.nopfp and self._has_profile_picture(target):
            return False
        if (
            flags.username_contains
            and flags.username_contains.casefold() not in target.name.casefold()
        ):
            return False
        if flags.before is not None and target.id >= flags.before:
            return False
        if flags.after is not None and target.id <= flags.after:
            return False

        if filters.created_age is not None:
            created_at = target.created_at
            if (now - created_at).total_seconds() > filters.created_age:
                return False

        if isinstance(target, discord.User):
            return True

        if (
            flags.display_contains
            and flags.display_contains.casefold() not in target.display_name.casefold()
        ):
            return False
        if flags.nick_contains and (
            not target.nick
            or flags.nick_contains.casefold() not in target.nick.casefold()
        ):
            return False
        if flags.role is not None and flags.role not in target.roles:
            return False
        if flags.noroles and len(target.roles) > 1:
            return False
        if flags.timedout and not target.is_timed_out():
            return False
        if filters.statuses and target.status not in filters.statuses:
            return False
        if filters.joined_age is not None:
            if (
                target.joined_at is None
                or (now - target.joined_at).total_seconds() > filters.joined_age
            ):
                return False
        return True

    async def _resolve_user_filter(
        self, ctx: GuildContext, users: str | None
    ) -> set[int] | None:
        if not users:
            return None
        try:
            values = shlex.split(users)
        except ValueError as error:
            raise commands.BadArgument(
                "The `-users` value has invalid quoting."
            ) from error
        if not values:
            raise commands.BadArgument(
                "Provide at least one mention or ID for `-users`."
            )

        converter = commands.UserConverter()
        selected_ids: set[int] = set()
        for value in values:
            match = re.fullmatch(r"(?:<@!?(\d+)>|(\d+))", value)
            if match:
                selected_ids.add(int(match.group(1) or match.group(2)))
                continue
            if ctx.message is None:
                raise commands.BadArgument(
                    f"`{value}` is not a user mention or Discord user ID."
                )
            try:
                user = await converter.convert(ctx, value)
            except commands.BadArgument as error:
                raise commands.BadArgument(
                    f"I could not find a Discord user from `{value}`."
                ) from error
            selected_ids.add(user.id)
        return selected_ids

    @staticmethod
    async def _presence_members(
        guild: discord.Guild, user_ids: list[int]
    ) -> list[discord.Member]:
        # REST members default to offline. Ask the gateway for presences explicitly.
        try:
            members = await guild.query_members(
                user_ids=user_ids, limit=100, presences=True, cache=False
            )
        except (OSError, discord.DiscordException, RuntimeError) as error:
            raise commands.BadArgument(
                "I could not verify live Discord statuses. Try again later."
            ) from error
        by_id = {member.id: member for member in members}
        known_statuses = tuple(discord.Status)
        if any(
            uid not in by_id or by_id[uid].status not in known_statuses
            for uid in user_ids
        ):
            raise commands.BadArgument("Some member statuses could not be verified.")
        return [by_id[uid] for uid in user_ids]

    async def _find_targets(
        self,
        ctx: GuildContext,
        action: str,
        filters: MassFilters,
    ) -> list[MassPreview]:
        matches: list[MassPreview] = []
        count = filters.flags.count
        if action == "unban":
            try:
                async for entry in ctx.guild.bans(limit=None):
                    if self._matches(entry.user, filters):
                        matches.append(
                            MassPreview(entry.user.id, ban_reason=entry.reason)
                        )
                        if len(matches) == count:
                            break
            except discord.HTTPException as error:
                raise commands.BadArgument(
                    "I could not read this server's ban list."
                ) from error
            return matches

        try:
            members = [member async for member in ctx.guild.fetch_members(limit=None)]
        except discord.HTTPException:
            members = list(ctx.guild.members)

        if filters.selected_user_ids is not None:
            members = [m for m in members if m.id in filters.selected_user_ids]
        for batch in discord.utils.as_chunks(members, 100):
            if filters.statuses:
                batch = await self._presence_members(ctx.guild, [m.id for m in batch])
            for member in batch:
                if action == "unnick" and not member.nick:
                    continue
                if self._matches(member, filters) and self._member_is_manageable(
                    ctx.author, member
                ):
                    matches.append(
                        MassPreview(member.id, member.joined_at, member.nick)
                    )
                    if len(matches) == count:
                        return matches
        return matches

    async def _current_target(
        self,
        guild: discord.Guild,
        action: str,
        preview: MassPreview,
        filters: MassFilters,
    ) -> MassTarget | None:
        if action == "unban":
            ban = await guild.fetch_ban(discord.Object(id=preview.user_id))
            if ban.reason == preview.ban_reason and self._matches(ban.user, filters):
                return ban.user
            return None

        if filters.statuses:
            (member,) = await self._presence_members(guild, [preview.user_id])
        else:
            member = await guild.fetch_member(preview.user_id)
        if member.joined_at != preview.joined_at or not self._matches(member, filters):
            return None
        if action in {"nick", "unnick"} and member.nick != preview.previous_nick:
            return None
        return member

    async def _apply_mass_change(
        self,
        ctx: GuildContext,
        action: str,
        target: MassTarget,
        preview: MassPreview,
        nickname: str | None,
    ) -> MassChange:
        reason = _mass_reason(ctx, action)
        applied_nick = None
        if action == "ban":
            await ctx.guild.ban(target, reason=reason, delete_message_seconds=0)
        elif action == "unban":
            await ctx.guild.unban(target, reason=reason)
        elif action == "kick":
            if not isinstance(target, discord.Member):
                raise commands.BadArgument("Mass kick can only target current members.")
            await ctx.guild.kick(target, reason=reason)
        elif action in {"nick", "unnick"}:
            if not isinstance(target, discord.Member):
                raise commands.BadArgument(
                    f"Mass {action} can only target current members."
                )
            applied_nick = nickname if action == "nick" else None
            edited = await target.edit(nick=applied_nick, reason=reason)
            if edited is not None:
                applied_nick = edited.nick
        else:
            raise RuntimeError(f"Unknown mass action: {action}")
        return MassChange(preview, reason, applied_nick)

    @staticmethod
    async def _can_restore_ban(
        guild: discord.Guild, user: discord.Object, reason: str
    ) -> bool:
        # An absent ban alone cannot distinguish our unban from a later moderator's.
        me = guild.me
        if me is None or not me.guild_permissions.view_audit_log:
            return False
        # shortcut: skip older unbans; paginate if large runs need deeper undo.
        async for entry in guild.audit_logs(
            limit=100, action=discord.AuditLogAction.unban
        ):
            if getattr(entry.target, "id", None) == user.id:
                if entry.user_id != me.id or entry.reason != reason:
                    return False
                break
        else:
            return False

        try:
            await guild.fetch_ban(user)
        except discord.NotFound as error:
            if error.code != 10026:  # Unknown Ban
                raise
        else:
            return False
        try:
            await guild.fetch_member(user.id)
        except discord.NotFound as error:
            if error.code != 10007:  # Unknown Member
                raise
            return True
        return False  # Never re-ban someone who has rejoined.

    async def _undo_mass_changes(
        self,
        ctx: GuildContext,
        action: str,
        changes: list[MassChange],
    ) -> tuple[int, int]:
        if action == "kick":
            return 0, len(changes)
        succeeded = failed = 0
        reason = _mass_reason(ctx, action, undo=True)
        for change in reversed(changes):
            preview = change.preview
            user = discord.Object(id=preview.user_id)
            try:
                if action == "ban":
                    ban = await ctx.guild.fetch_ban(user)
                    if ban.reason != change.reason:
                        continue
                    self._ensure_mass_permissions(ctx, action, current=True)
                    await ctx.guild.unban(user, reason=reason)
                elif action == "unban":
                    if not await self._can_restore_ban(ctx.guild, user, change.reason):
                        continue
                    self._ensure_mass_permissions(ctx, action, current=True)
                    await ctx.guild.ban(user, reason=reason, delete_message_seconds=0)
                elif action in {"nick", "unnick"}:
                    member = await ctx.guild.fetch_member(user.id)
                    actor = self._ensure_mass_permissions(ctx, action, current=True)
                    if (
                        member.joined_at != preview.joined_at
                        or member.nick != change.applied_nick
                        or not self._member_is_manageable(actor, member)
                    ):
                        continue
                    await member.edit(nick=preview.previous_nick, reason=reason)
                else:
                    raise RuntimeError("Unsupported undo target")
            except commands.CheckFailure:
                break
            except discord.NotFound:
                continue
            except discord.HTTPException:
                failed += 1
            else:
                succeeded += 1
        return succeeded, failed

    async def _run_mass(
        self,
        ctx: GuildContext,
        action: str,
        targets: list[MassPreview],
        filters: MassFilters,
        nickname: str | None = None,
    ) -> None:
        action_label = {
            "nick": "Nickname change",
            "unnick": "Nickname removal",
        }.get(action, f"Mass {action}")
        view = MassOperationView(self, ctx, action, [])
        view.message = await ctx.send(
            f"{action_label}: **0/{len(targets):,}**",
            view=view,
        )
        succeeded = failed = 0
        status = "complete"
        for index, preview in enumerate(targets, start=1):
            if view.cancel_requested.is_set():
                break
            try:
                target = await self._current_target(ctx.guild, action, preview, filters)
                actor = self._ensure_mass_permissions(ctx, action, current=True)
                if view.cancel_requested.is_set():
                    break
                if target is None or (
                    isinstance(target, discord.Member)
                    and not self._member_is_manageable(actor, target)
                ):
                    continue
                change = await self._apply_mass_change(
                    ctx, action, target, preview, nickname
                )
            except commands.CheckFailure:
                status = "stopped (could not verify permissions)"
                break
            except commands.BadArgument:
                status = "stopped (could not verify targets)"
                break
            except discord.NotFound:
                continue
            except discord.HTTPException:
                failed += 1
            else:
                view.changes.append(change)
                succeeded += 1

            if index == 1 or index % 5 == 0 or index == len(targets):
                try:
                    await view.message.edit(
                        content=(
                            f"{action_label}: **{index:,}/{len(targets):,}** processed"
                            + (f", **{failed:,}** failed" if failed else "")
                            + (" (cancelling)" if view.cancel_requested.is_set() else "")
                        ),
                        view=view,
                    )
                except discord.HTTPException:
                    pass

        view.running = False
        view.cancel_button.disabled = True
        if action != "kick" and not view.changes:
            view.undo_button.disabled = True
        if view.cancel_requested.is_set():
            status = "cancelled"
        result = f"**{succeeded:,}** changed"
        if failed:
            result += f", **{failed:,}** failed"
        if skipped := len(targets) - succeeded - failed:
            result += f", **{skipped:,}** skipped"
        if view.message:
            await view.message.edit(
                content=f"{action_label} {status}: {result}.",
                view=view,
            )
        ctx.bot.dispatch(
            "logger_fishie_moderation",
            ctx.guild,
            f"{action_label} {status}",
            result,
            None,
            ctx.author,
            None,
        )

    async def _mass_command(
        self,
        ctx: GuildContext,
        action: str,
        flags: MassFlags,
        nickname: str | None = None,
    ) -> None:
        self._ensure_mass_permissions(ctx, action)
        if action == "nick" and not nickname:
            raise commands.BadArgument("Mass nick needs the nickname to apply.")
        if nickname is not None and len(nickname) > 32:
            raise commands.BadArgument("Nicknames cannot be longer than 32 characters.")

        async with ctx.typing():
            filters = await self._validate_flags(ctx, flags, action)
            targets = await self._find_targets(ctx, action, filters)
        if not targets:
            await ctx.send("No eligible users matched.")
            return

        users = f"**{plural(len(targets)):user}**"
        if nickname:
            name = discord.utils.escape_mentions(discord.utils.escape_markdown(nickname))
            preview = f"Set the nickname for {users} to **{name}**?"
        elif action == "unnick":
            preview = f"Remove nicknames from {users}?"
        else:
            preview = f"{action.capitalize()} {users}?"
        confirmed = await ctx.prompt(preview, confirm_label="Yes", cancel_label="No")
        if not confirmed:
            await ctx.send("Mass action cancelled.")
            return
        self._ensure_mass_permissions(ctx, action, current=True)
        await self._run_mass(ctx, action, targets, filters, nickname)

    @commands.hybrid_group(
        name="mass",
        invoke_without_command=True,  # pyright: ignore[reportCallIssue]
        extras={"usage": "<ban|unban|nick|unnick|kick> " + MASS_USAGE},
    )
    @commands.guild_only()
    @commands.check(_mass_manager_check)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mass(self, ctx: GuildContext) -> None:
        """Preview and confirm a moderation action for multiple users."""
        if ctx.invoked_subcommand is None:
            await ctx.send(
                "Use `mass ban`, `mass unban`, `mass nick`, `mass unnick`, or `mass kick` "
                "with filters."
            )

    @mass.command(
        name="ban",
        description="Preview and ban matching members.",
        extras={"usage": MASS_USAGE, "flags": MASS_FLAGS},
    )
    @commands.bot_has_guild_permissions(ban_members=True)
    @commands.guild_only()
    @app_commands.check(_mass_app_manager_check)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mass_ban(self, ctx: GuildContext, *, flags: MassFlags) -> None:
        """Ban every matching member after showing a confirmation count."""
        await self._mass_command(ctx, "ban", flags)

    @mass.command(
        name="unban",
        description="Preview and unban matching users.",
        extras={"usage": MASS_USAGE, "flags": MASS_UNBAN_FLAGS},
    )
    @commands.bot_has_guild_permissions(ban_members=True)
    @commands.guild_only()
    @app_commands.check(_mass_app_manager_check)
    @app_commands.checks.bot_has_permissions(ban_members=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mass_unban(self, ctx: GuildContext, *, flags: MassFlags) -> None:
        """Unban every matching user after showing a confirmation count."""
        await self._mass_command(ctx, "unban", flags)

    @mass.command(
        name="nick",
        description="Preview and set a nickname for matching members.",
        extras={"usage": f"<nickname> {MASS_USAGE}", "flags": MASS_FLAGS},
    )
    @commands.bot_has_guild_permissions(manage_nicknames=True)
    @commands.guild_only()
    @app_commands.check(_mass_app_manager_check)
    @app_commands.checks.bot_has_permissions(manage_nicknames=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    @app_commands.describe(nickname="The nickname to apply to every matching member.")
    async def mass_nick(
        self, ctx: GuildContext, nickname: str, *, flags: MassFlags
    ) -> None:
        """Set the same nickname for every matching member."""
        await self._mass_command(ctx, "nick", flags, nickname)

    @mass.command(
        name="unnick",
        description="Preview and remove nicknames from matching members.",
        extras={"usage": MASS_USAGE, "flags": MASS_FLAGS},
    )
    @commands.bot_has_guild_permissions(manage_nicknames=True)
    @commands.guild_only()
    @app_commands.check(_mass_app_manager_check)
    @app_commands.checks.bot_has_permissions(manage_nicknames=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mass_unnick(self, ctx: GuildContext, *, flags: MassFlags) -> None:
        """Remove nicknames from every matching member."""
        await self._mass_command(ctx, "unnick", flags)

    @mass.command(
        name="kick",
        description="Preview and kick matching members.",
        extras={"usage": MASS_USAGE, "flags": MASS_FLAGS},
    )
    @commands.bot_has_guild_permissions(kick_members=True)
    @commands.guild_only()
    @app_commands.check(_mass_app_manager_check)
    @app_commands.checks.bot_has_permissions(kick_members=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def mass_kick(self, ctx: GuildContext, *, flags: MassFlags) -> None:
        """Kick every matching member after showing a confirmation count."""
        await self._mass_command(ctx, "kick", flags)
