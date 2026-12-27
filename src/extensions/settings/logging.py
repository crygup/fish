from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Dict, List, Literal, Optional, cast

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from core.cache import guild_category
from services.history.messages import set_message_tracking
from services.privacy.deletions import (
    RESTORE_NOTICE,
    delete_account,
    delete_statuses,
    deletion,
    ensure_wagers_settled,
    flush_click_history,
    restore,
)
from services.privacy.tracking import (
    guild_preferences,
    save_guild_tracking,
    save_user_tracking,
)
from services.privacy.visibility import (
    HISTORY_CATEGORIES,
    save_privacy,
    user_preferences,
)
from utils import AuthorLayoutView
from utils.formats import plural

if TYPE_CHECKING:
    from extensions.context import Context, GuildContext


class MessageTrackingView(AuthorLayoutView):
    """Only the account owner can opt into collection or historical imports."""

    def __init__(self, ctx: Context) -> None:
        super().__init__(ctx, timeout=180)
        self._render()

    def _render(self) -> None:
        self.clear_items()
        cache = self.ctx.bot.db_cache
        self.enabled = self.ctx.author.id in cache.message_tracking_users
        paused = self.ctx.author.id in cache.tracking_disabled_users
        state = "Paused" if paused and self.enabled else "On" if self.enabled else "Off"
        label = "Turn off" if self.enabled else "Turn on"
        button = discord.ui.Button(
            label=label,
            style=(
                discord.ButtonStyle.danger
                if self.enabled
                else discord.ButtonStyle.success
            ),
        )
        button.callback = self._toggle
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    f"## Message tracking: {state}\nOnly you can view your message history."
                ),
                discord.ui.ActionRow(button),
                accent_color=self.ctx.bot.embedcolor,
            )
        )

    async def _toggle(self, interaction: discord.Interaction) -> None:
        if not await set_message_tracking(
            self.ctx.bot, self.ctx.author.id, enabled=not self.enabled
        ):
            await interaction.response.send_message(
                "Turn on tracking in `/settings privacy` first.", ephemeral=True
            )
            return
        self._render()
        await interaction.response.edit_message(view=self)


class ReactionTrackingView(discord.ui.LayoutView):
    """Explicit opt-in control for reaction history."""

    def __init__(self, ctx: Context, enabled: bool) -> None:
        super().__init__(timeout=180)
        self.ctx = ctx
        self.enabled = enabled
        self._render()

    def _render(self) -> None:
        self.clear_items()
        state = "On" if self.enabled else "Off"
        button = discord.ui.Button(
            label="Turn off" if self.enabled else "Turn on",
            style=(
                discord.ButtonStyle.danger
                if self.enabled
                else discord.ButtonStyle.success
            ),
        )
        button.callback = self._toggle
        self.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(
                    f"## Reaction tracking: {state}\n"
                    "Only reactions on other people's messages count."
                ),
                discord.ui.ActionRow(button),
                accent_color=self.ctx.bot.embedcolor,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.ctx.author.id:
            return True
        await interaction.response.send_message(
            "Only the person who opened this setting can change it.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def _toggle(self, interaction: discord.Interaction) -> None:
        saved = await save_user_tracking(
            self.ctx.bot, self.ctx.author.id, {"reactions": not self.enabled}
        )
        self.enabled = "reactions" not in saved["items"]
        self._render()
        await interaction.response.edit_message(
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class Dropdown(discord.ui.Select):
    def __init__(
        self, ctx: Context, data: Dict[str, List], guild_id: Optional[int] = None
    ):
        options = []
        self.ctx = ctx
        self.data = data
        self.guild_id = guild_id

        for key, items in data.items():
            options.append(
                discord.SelectOption(label=items[0], emoji=items[1], value=key),
            )

        super().__init__(
            placeholder="Choose what Fishie saves",
            min_values=1,
            max_values=1,
            options=options,
        )

    def update_options(self):
        self.options.clear()
        for key, items in self.data.items():
            self.options.append(
                discord.SelectOption(label=items[0], emoji=items[1], value=key)
            )

    async def callback(self, interaction: discord.Interaction):
        key = self.values[0]
        changes = {key: self.data[key][1] == "🔴"}
        if self.guild_id:
            saved = await save_guild_tracking(self.ctx.bot, self.guild_id, changes)
        else:
            saved = await save_user_tracking(self.ctx.bot, self.ctx.author.id, changes)
        for key, item in self.data.items():
            item[1] = "🔴" if key in saved["items"] else "🟢"
        self.update_options()
        await interaction.response.edit_message(
            view=self.view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class DropdownView(AuthorLayoutView):
    def __init__(
        self,
        ctx: Context,
        data: Dict[str, List],
        guild_id: Optional[int] = None,
        *,
        intro: str | None = None,
    ):
        super().__init__(ctx, timeout=180)
        self.status = discord.ui.TextDisplay(
            intro
            or (
                "## Tracking settings\n"
                "Choose a category to enable or disable its tracking."
            )
        )
        self.dropdown = Dropdown(ctx, data, guild_id=guild_id)
        self.add_item(
            discord.ui.Container(
                self.status,
                discord.ui.ActionRow(self.dropdown),
                accent_color=ctx.bot.embedcolor,
            )
        )


_VOICE_LABEL = "Voice and music"

TRACKING_CATEGORY_LABELS: dict[str, str] = {
    "avatar": "Avatars",
    "username": "Usernames",
    "display": "Display names",
    "stag": "Server tags",
    "nickname": "Nicknames",
    "discrim": "Discriminators",
    "joins": "Server joins",
    "voice": _VOICE_LABEL,
    "xp": "XP and message counts",
    "commands": "Command usage",
    "status": "Statuses",
    "activity": "Activities",
    "pokemon": "Pokémon solves",
    "corn": "Corn reactions",
    "emoji": "Emoji statistics",
    "downloads": "Download statistics",
    "reactions": "Reaction history",
    "snipe": "Deleted and edited messages (Snipe)",
    "games": "Game statistics",
    "currency": "Wallet and currency history",
}

# Whitelisted SQL targets used by ``settings delete``.  Table and column names
# never come from user input; the command only resolves a user-facing alias to
# one of these static entries before constructing a query.
_DELETE_SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    "avatar": (("avatars", "user_id"), ("guild_avatars", "member_id")),
    "username": (("username_logs", "user_id"),),
    "display": (("display_name_logs", "user_id"),),
    "display_name": (("display_name_logs", "user_id"),),
    "nickname": (("nickname_logs", "user_id"),),
    "servertag": (("stag_logs", "user_id"),),
    "stag": (("stag_logs", "user_id"),),
    "discrim": (("discrim_logs", "user_id"),),
    "discriminators": (("discrim_logs", "user_id"),),
    "joins": (("member_join_logs", "member_id"),),
    "voice": (("voice_sessions", "user_id"), ("voice_plays", "user_id")),
    "status": (("user_status_history", "user_id"), ("user_status_active", "user_id"), ("user_statuses", "user_id")),
    "commands": (("command_logs", "user_id"),),
    "xp": (("message_xp", "user_id"),),
    "pokemon": (("pokemon_solves", "user_id"), ("pokemon_guesses", "author_id")),
    "corn": (("corn_reacts", "giver_id"), ("corn_reacts", "receiver_id")),
    "emoji": (("emoji_stats", "author_id"),),
    "downloads": (("download_stats", "user_id"), ("download_events", "user_id")),
    "reactions": (("reaction_logs", "giver_id"), ("reaction_logs", "receiver_id")),
    "messages": (("tracked_messages", "user_id"),),
    "games": (
        ("click_reefs", "user_id"),
        ("click_reef_contributions", "user_id"),
        ("click_reef_weeks", "user_id"),
        ("click_user_totals", "user_id"),
        ("click_user_guild_totals", "user_id"),
        ("game_2048_stats", "user_id"),
        ("game_2048_games", "user_id"),
        ("wordle_games", "user_id"),
        ("wordle_stats", "user_id"),
        ("streak_game_stats", "user_id"),
        ("wordbomb_stats", "user_id"),
        ("lastletter_stats", "user_id"),
        ("tictactoe_games", "player_x_id"),
        ("tictactoe_games", "player_o_id"),
        ("connectfour_games", "player_yellow_id"),
        ("connectfour_games", "player_red_id"),
        ("lightsout_games", "user_id"),
    ),
    "currency": (
        ("currency_transactions", "user_id"),
        ("currency_claims", "user_id"),
        ("currency_daily_rewards", "user_id"),
        ("currency_wagers", "user_id"),
        ("currency_gambling_stats", "user_id"),
        ("currency_wallets", "user_id"),
        ("lottery_tickets", "user_id"),
        ("lottery_rounds", "winner_user_id"),
    ),
}

_DELETE_ALIASES = {
    "display-name": "display_name",
    "avatars": "avatar",
    "display-names": "display_name",
    "display names": "display_name",
    "server-tag": "servertag",
    "server-tags": "servertag",
    "discriminator": "discriminators",
    "join": "joins",
    "calls": "voice",
    "game": "games",
    "game-history": "games",
    "reaction": "reactions",
    "message": "messages",
    "download": "downloads",
    "commands": "commands",
}

# Slash choices use the short form; text commands also accept aliases.
_DELETE_CATEGORY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("Avatars", "avatar"),
    ("Usernames", "username"),
    ("Display names", "display-name"),
    ("Nicknames", "nickname"),
    ("Server tags", "servertag"),
    ("Discriminators", "discriminator"),
    ("Server joins", "joins"),
    (_VOICE_LABEL, "voice"),
    ("Status history", "status"),
    ("Command logs", "commands"),
    ("XP history", "xp"),
    ("Pokémon data", "pokemon"),
    ("Corn reactions", "corn"),
    ("Emoji statistics", "emoji"),
    ("Download statistics", "downloads"),
    ("Reaction history", "reactions"),
    ("Message history", "messages"),
    ("Game statistics", "games"),
    ("Wallet and currency history", "currency"),
)

_LOG_CHOICES = [
    app_commands.Choice(name=label, value=value)
    for label, value in _DELETE_CATEGORY_OPTIONS
]
_ENTRY_CHOICES = [c for c in _LOG_CHOICES if c.value not in {"messages", "voice"}]

# Only entries with a stable key can be selected individually. Fetch just the
# preview fields, never the underlying media, message content or move history.
_DATED_LOGS = {"command_logs", "emoji_stats"}
_ENTRY_PREVIEWS = {
    "avatars": ("Avatar", "created_at"),
    "guild_avatars": ("Server avatar", "created_at"),
    "username_logs": ("Username", "username, created_at"),
    "display_name_logs": ("Display name", "display_name, created_at"),
    "nickname_logs": ("Nickname", "nickname, created_at"),
    "stag_logs": ("Server tag", "tag, created_at"),
    "discrim_logs": ("Discriminator", "discrim, created_at"),
    "member_join_logs": ("Server join", "time"),
    "user_status_active": ("Current status", "status, started_at"),
    "user_status_history": ("Status", "status, started_at"),
    "command_logs": ("Command", "command, created_at"),
    "message_xp": ("XP and message counts", "xp"),
    "pokemon_solves": ("Pokémon", "pokemon_name, created_at"),
    "corn_reacts": ("Corn reaction", "created_at"),
    "emoji_stats": ("Emoji", "emoji_id, created_at"),
    "download_events": ("Download", "site, downloaded_at"),
    "reaction_logs": ("Reaction", "emoji_name, created_at"),
    "connectfour_games": ("Connect Four", "started_at"),
    "game_2048_games": ("2048", "started_at"),
    "wordle_games": ("Wordle", "started_at"),
    "lightsout_games": ("Lights Out", "started_at"),
    "tictactoe_games": ("Tic-Tac-Toe", "started_at"),
    "currency_transactions": ("Transaction", "source, created_at"),
    "currency_wagers": ("Wager", "source, created_at"),
    "lottery_tickets": ("Lottery ticket", "purchased_at"),
}


def _entry_specs(category: str):
    for table, column in _DELETE_SPECS.get(category, ()):
        if table in _ENTRY_PREVIEWS:
            scope = f"{column} = $1"
            if table == "currency_wagers":
                scope += " AND status <> 'open'"
            yield table, scope


def _entry_label(table: str, row: Any) -> str:
    label, fields = _ENTRY_PREVIEWS[table]
    for field in fields.split(", "):
        value = row[field]
        if isinstance(value, datetime):
            label += f" ({value:%b %d, %Y %H:%M} UTC)"
        elif value is not None:
            label += f": {' '.join(str(value).split())[:48]}"
    return label[:100]


_SERVER_DELETE_SPECS: dict[str, tuple[tuple[str, str], ...]] = {
    "avatars": (("guild_avatars", "guild_id"),),
    "icons": (("guild_icons", "guild_id"),),
    "names": (("guild_name_logs", "guild_id"),),
    "joins": (("member_join_logs", "guild_id"), ("guild_join_logs", "guild_id")),
    "voice": (("voice_sessions", "guild_id"), ("voice_plays", "guild_id")),
    "status": (("user_status_history", "guild_id"), ("user_status_active", "guild_id"), ("user_statuses", "guild_id")),
    "commands": (("command_logs", "guild_id"),),
    "emoji": (("emoji_stats", "guild_id"),),
    "downloads": (("download_events", "guild_id"),),
    "corn": (("corn_reacts", "guild_id"),),
    "reactions": (("reaction_logs", "guild_id"),),
    "messages": (("tracked_messages", "guild_id"),),
    "click-reef": (
        ("click_reef_weeks", "guild_id"),
        ("click_reef_contributions", "guild_id"),
        ("click_reef_projects", "guild_id"),
    ),
    "tags": (("tags", "guild_id"),),
    "mudae": (
        ("mudae_wishes", "guild_id"),
        ("mudae_recent_claims", "guild_id"),
        ("mudae_timers", "guild_id"),
        ("mudae_series_bundles", "guild_id"),
        ("mudae_series", "source_guild_id"),
    ),
}
_SERVER_DELETE_SPECS["all"] = tuple(dict.fromkeys(
    spec for group in _SERVER_DELETE_SPECS.values() for spec in group
))

_SERVER_DELETE_CATEGORY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("All server data", "all"),
    ("Avatars", "avatars"),
    ("Icons", "icons"),
    ("Server names", "names"),
    ("Member joins", "joins"),
    (_VOICE_LABEL, "voice"),
    ("Status history", "status"),
    ("Command logs", "commands"),
    ("Emoji statistics", "emoji"),
    ("Download statistics", "downloads"),
    ("Corn reactions", "corn"),
    ("Reaction history", "reactions"),
    ("Message history", "messages"),
    ("Click Reef", "click-reef"),
    ("Server tags", "tags"),
    ("Mudae data", "mudae"),
)


class TrackingCategorySelect(discord.ui.Select):
    """Collection switches. Messages and reactions require individual opt-ins."""

    def __init__(self, parent: "TrackingSettingsView") -> None:
        self.parent_view = parent
        options: list[discord.SelectOption] = []
        bulk_label = "Turn off all tracking" if parent.all_state() is True else "Turn on standard tracking"
        hints = {
            "all": (
                "This also turns off message and reaction tracking."
                if parent.all_state() is True
                else "Messages and reactions need to be turned on separately."
            ),
            "snipe": "Where enabled, members can see the latest edit or deletion for up to 10 minutes.",
            "currency": "Turning this off also disables Coin commands.",
        }
        for key, label in (("all", bulk_label), *TRACKING_CATEGORY_LABELS.items()):
            state = parent.all_state() if key == "all" else parent.category_enabled(key)
            options.append(
                discord.SelectOption(
                    label=label,
                    value=key,
                    description=hints.get(key),
                    emoji=(
                        "\u26aa"
                        if state is None
                        else "\U0001f7e2" if state else "\U0001f534"
                    ),
                )
            )
        options.append(discord.SelectOption(
            label="Message tracking…", value="messages",
            description="Only you can view your message history.",
        ))
        super().__init__(
            placeholder="Choose what Fishie saves",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        value = self.values[0] if self.values else ""
        if value == "messages":
            await interaction.response.send_message(
                view=MessageTrackingView(self.parent_view.ctx), ephemeral=True
            )
            return
        await self.parent_view.toggle_category(value)
        await interaction.response.edit_message(
            view=self.parent_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class HistoryVisibilitySelect(discord.ui.Select):
    def __init__(self, parent: "TrackingSettingsView"):
        self.panel = parent
        options = []
        for key, label in HISTORY_CATEGORIES.items():
            public = parent.history_visibility.get(key, parent.history_public)
            enabled = parent.category_enabled(key)
            options.append(discord.SelectOption(
                label=label, value=key,
                description=("Public → make private" if public else "Private → make public")
                if enabled else "Private while tracking is off",
            ))
        super().__init__(placeholder="Change who can see your history", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        key = self.values[0]
        if not self.panel.category_enabled(key):
            await interaction.response.send_message("Tracking is off for this category.", ephemeral=True)
            return
        public = self.panel.history_visibility.get(key, self.panel.history_public)
        await self.panel.change_visibility(interaction, history_visibility={key: not public})


class TrackingSettingsView(AuthorLayoutView):
    """Unified personal tracking/privacy controls.

    Category tracking is intentionally separate from deletion.  Deletion is
    exposed through ``settings delete`` so an accidental dropdown click can
    never remove stored history.
    """

    def __init__(
        self,
        ctx: Context,
        *,
        tracking_enabled: bool,
        history_public: bool,
        history_visibility: dict[str, bool] | None = None,
        game_tracking_enabled: bool = True,
        game_history_public: bool = True,
        currency_tracking_enabled: bool = True,
        opted_out: list[str] | None = None,
        reaction_tracking_enabled: bool = False,
    ) -> None:
        super().__init__(ctx, timeout=300)
        self.tracking_enabled = tracking_enabled
        self.history_public = history_public
        self.history_visibility = history_visibility or {}
        self.game_tracking_enabled = game_tracking_enabled
        self.game_history_public = game_history_public
        self.currency_tracking_enabled = currency_tracking_enabled
        self.reaction_tracking_enabled = reaction_tracking_enabled
        self.opted_out = set(opted_out or ())
        self.status = discord.ui.TextDisplay("")
        self._render()

    def category_enabled(self, key: str) -> bool:
        if key == "all":
            all_state = self.all_state()
            return bool(all_state)
        if not self.tracking_enabled:
            return False
        if key == "games":
            return self.game_tracking_enabled
        if key == "currency":
            return self.currency_tracking_enabled
        if key == "reactions":
            return self.reaction_tracking_enabled
        return key not in self.opted_out

    def all_state(self) -> bool | None:
        states = [self.category_enabled(key) for key in TRACKING_CATEGORY_LABELS if key != "reactions"]
        if all(states):
            return True
        if not any(states):
            return False
        return None

    def _render(self) -> None:
        self.clear_items()
        history_label = (
            "Make history private"
            if self.history_public
            else "Make history public"
        )
        history_style = (
            discord.ButtonStyle.danger
            if self.history_public
            else discord.ButtonStyle.success
        )
        history_button = discord.ui.Button(label=history_label, style=history_style)
        game_history_label = (
            "Make game history private"
            if self.game_history_public
            else "Make game history public"
        )
        game_history_button = discord.ui.Button(
            label=game_history_label,
            style=(
                discord.ButtonStyle.danger
                if self.game_history_public
                else discord.ButtonStyle.success
            ),
        )
        history_button.callback = self._toggle_history
        game_history_button.callback = self._toggle_game_history
        self.dropdown = TrackingCategorySelect(self)
        self.status.content = "## Tracking settings"
        self.add_item(
            discord.ui.Container(
                self.status,
                discord.ui.ActionRow(history_button, game_history_button),
                discord.ui.ActionRow(HistoryVisibilitySelect(self)),
                discord.ui.ActionRow(self.dropdown),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "-# Delete data: `fish settings delete`"
                ),
                accent_color=self.ctx.bot.embedcolor,
            )
        )

    def _apply_saved(self, saved: dict[str, Any]) -> None:
        self.history_public = saved["history_public"]
        self.history_visibility = saved["history_visibility"]
        self.game_history_public = saved["game_history_public"]
        self.tracking_enabled = saved["tracking_enabled"]
        if "items" in saved:
            items = set(saved["items"])
            self.game_tracking_enabled = "games" not in items
            self.currency_tracking_enabled = "currency" not in items
            self.reaction_tracking_enabled = "reactions" not in items
            self.opted_out = items - {"games", "currency", "reactions"}
        self._render()

    async def change_visibility(
        self, interaction: discord.Interaction, **changes: Any
    ) -> None:
        self._apply_saved(await save_privacy(self.ctx.bot, self.ctx.author.id, **changes))
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _toggle_history(self, interaction: discord.Interaction) -> None:
        await self.change_visibility(interaction, history_public=not self.history_public)

    async def _toggle_game_history(self, interaction: discord.Interaction) -> None:
        await self.change_visibility(interaction, game_history_public=not self.game_history_public)

    async def toggle_category(self, key: str) -> None:
        all_enabled = None
        if key == "all":
            all_enabled = self.all_state() is not True
            changes = {k: all_enabled for k in TRACKING_CATEGORY_LABELS if k != "reactions"}
        elif key in TRACKING_CATEGORY_LABELS:
            changes = {key: not self.category_enabled(key)}
        else:
            return
        saved = await save_user_tracking(
            self.ctx.bot, self.ctx.author.id, changes, all_enabled=all_enabled
        )
        self._apply_saved(saved)


SERVER_TRACKING_CATEGORY_LABELS: dict[str, str] = {
    "avatar": "Server avatar history",
    "icon": "Server icon history",
    "name": "Server name history",
    "joins": "Member join history",
    "voice": _VOICE_LABEL,
    "status": "Member status history",
    "commands": "Server command logs",
    "emoji": "Emoji statistics",
    "downloads": "Download statistics",
    "corn": "Corn reactions",
    "reactions": "Reaction history",
    "messages": "Message history",
    "tags": "Server tags",
    "mudae": "Mudae wishes and timers",
}


class GuildTrackingCategorySelect(discord.ui.Select):
    """Aggregate and per-category server tracking switch."""

    def __init__(self, parent: "GuildTrackingSettingsView") -> None:
        self.parent_view = parent
        options: list[discord.SelectOption] = []
        for key, label in (("all", "All"), *SERVER_TRACKING_CATEGORY_LABELS.items()):
            state = parent.all_state() if key == "all" else parent.category_enabled(key)
            options.append(
                discord.SelectOption(
                    label=label,
                    value=key,
                    emoji=(
                        "\u26aa"
                        if state is None
                        else "\U0001f7e2" if state else "\U0001f534"
                    ),
                )
            )
        super().__init__(
            placeholder="Choose what Fishie saves for this server",
            min_values=1,
            max_values=1,
            options=options,
            disabled=not parent.tracking_enabled,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        key = self.values[0] if self.values else ""
        await self.parent_view.toggle_category(key)
        await interaction.response.edit_message(
            view=self.parent_view,
            allowed_mentions=discord.AllowedMentions.none(),
        )


class GuildTrackingSettingsView(AuthorLayoutView):
    """Server counterpart to :class:`TrackingSettingsView`.

    Guilds expose server-owned history and server-scoped activity categories;
    personal game/currency settings remain intentionally absent.
    """

    def __init__(
        self,
        ctx: GuildContext,
        *,
        tracking_enabled: bool,
        history_public: bool,
        opted_out: set[str],
    ) -> None:
        super().__init__(ctx, timeout=300)
        self.guild_ctx = ctx
        self.tracking_enabled = tracking_enabled
        self.history_public = history_public
        self.opted_out = {guild_category(item) for item in opted_out}
        self.status = discord.ui.TextDisplay("")
        self._render()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        guild = self.guild_ctx.guild
        if interaction.guild_id != guild.id:
            message = "These server tracking settings can only be used in their original server."
        elif interaction.user.id != self.guild_ctx.author.id:
            message = "Only the administrator who opened these settings can use them."
        else:
            member: discord.Member | None = (
                interaction.user
                if isinstance(interaction.user, discord.Member)
                else None
            )
            if member is None or member.guild.id != guild.id:
                member = guild.get_member(interaction.user.id)
            if member and (
                getattr(guild, "owner_id", None) == member.id
                or bool(
                    getattr(
                        getattr(member, "guild_permissions", None),
                        "manage_guild",
                        False,
                    )
                )
            ):
                return True
            message = (
                "You no longer have Manage Server permission to change server tracking."
            )
        await interaction.response.send_message(
            message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    def _render(self) -> None:
        self.clear_items()
        disable_label = (
            "Disable tracking" if self.tracking_enabled else "Enable tracking"
        )
        history_label = (
            "Make history private" if self.history_public else "Make history public"
        )
        tracking = discord.ui.Button(
            label=disable_label,
            style=(
                discord.ButtonStyle.danger
                if self.tracking_enabled
                else discord.ButtonStyle.success
            ),
        )
        history = discord.ui.Button(
            label=history_label,
            style=(
                discord.ButtonStyle.danger
                if self.history_public
                else discord.ButtonStyle.success
            ),
        )
        tracking.callback = self._toggle_tracking
        history.callback = self._toggle_history
        dropdown = GuildTrackingCategorySelect(self)
        self.status.content = f"## Server tracking: {self.guild_ctx.guild.name}"
        self.add_item(
            discord.ui.Container(
                self.status,
                discord.ui.ActionRow(tracking, history),
                discord.ui.ActionRow(dropdown),
                discord.ui.Separator(),
                discord.ui.TextDisplay(
                    "-# Delete server data: `/config data delete`"
                ),
                accent_color=self.ctx.bot.embedcolor,
            )
        )

    def category_enabled(self, key: str) -> bool:
        if key == "all":
            state = self.all_state()
            return bool(state)
        if not self.tracking_enabled:
            return False
        return key not in self.opted_out

    def all_state(self) -> bool | None:
        states = [self.category_enabled(key) for key in SERVER_TRACKING_CATEGORY_LABELS]
        if all(states):
            return True
        if not any(states):
            return False
        return None

    async def _save(self, changes: dict[str, bool], **flags: bool) -> None:
        saved = await save_guild_tracking(
            self.guild_ctx.bot, self.guild_ctx.guild.id, changes, **flags
        )
        self.tracking_enabled = saved["tracking_enabled"]
        self.history_public = saved["history_public"]
        self.opted_out = set(saved["items"])
        self._render()

    async def toggle_category(self, key: str) -> None:
        if key == "all":
            target = self.all_state() is not True
            await self._save(
                dict.fromkeys(SERVER_TRACKING_CATEGORY_LABELS, target),
                tracking_enabled=target,
            )
        elif key in SERVER_TRACKING_CATEGORY_LABELS:
            await self._save({key: key in self.opted_out})

    async def _toggle_tracking(self, interaction: discord.Interaction) -> None:
        await self._save({}, tracking_enabled=not self.tracking_enabled)
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _toggle_history(self, interaction: discord.Interaction) -> None:
        await self._save({}, history_public=not self.history_public)
        await interaction.response.edit_message(
            view=self, allowed_mentions=discord.AllowedMentions.none()
        )


class Logging(Cog):
    async def privacy_settings_view(self, ctx: Context) -> TrackingSettingsView:
        saved = await user_preferences(self.bot.pool, ctx.author.id)
        return TrackingSettingsView(
            ctx,
            tracking_enabled=saved["tracking_enabled"],
            history_public=saved["history_public"],
            history_visibility=saved["history_visibility"],
            game_tracking_enabled=saved["game_tracking_enabled"],
            game_history_public=saved["game_history_public"],
            currency_tracking_enabled=saved["currency_tracking_enabled"],
            opted_out=saved["items"],
            reaction_tracking_enabled=saved["reactions"],
        )

    async def send_privacy_settings_interaction(
        self,
        ctx: Context,
        interaction: discord.Interaction,
    ) -> None:
        view = await self.privacy_settings_view(ctx)
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @cast(Any, commands.hybrid_group)(
        name="settings", fallback="user", invoke_without_command=True,
        extras={"disable_exempt": "server"},
    )
    async def settings(self, ctx: Context) -> None:
        """Choose what Fishie saves and who can see it."""
        view = await self.privacy_settings_view(ctx)
        view.message = await ctx.send(
            view=view,
            ephemeral=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @settings.group(name="birthday", invoke_without_command=True)
    async def settings_birthday(self, ctx: Context) -> None:
        """Set or clear your birthday."""
        await ctx.send_help(ctx.command)

    @settings_birthday.command(name="set")
    @app_commands.describe(
        time="Month and day, optionally a year, such as August 18th or 8/18/1998."
    )
    async def settings_birthday_set(self, ctx: Context, *, time: str) -> None:
        """Set your birthday after confirming the date."""
        command = self.bot.get_command("birthday set")
        if command is None:
            raise commands.BadArgument("Birthday commands are unavailable right now.")
        await ctx.invoke(cast(Any, command), time=time)

    @settings_birthday.command(name="clear", aliases=["remove"])
    async def settings_birthday_clear(self, ctx: Context) -> None:
        """Remove your saved birthday."""
        command = self.bot.get_command("birthday clear")
        if command is None:
            raise commands.BadArgument("Birthday commands are unavailable right now.")
        await ctx.invoke(cast(Any, command))

    @settings.command(name="wordle")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings_wordle(self, ctx: Context) -> None:
        """Configure your Wordle hard-mode and colourblind preferences."""
        # Import lazily to avoid loading the Fun extension while settings is
        # being imported by the extension loader.
        from extensions.fun.wordle import (
            WordleSettingsView,
            get_wordle_settings,
            save_wordle_settings,
        )

        hard_mode, colourblind_mode = await get_wordle_settings(
            self.bot.pool, ctx.author.id
        )

        async def save(user_id: int, hard: bool, colourblind: bool) -> None:
            await save_wordle_settings(self.bot.pool, user_id, hard, colourblind)

        await ctx.send(
            view=WordleSettingsView(
                ctx.author.id,
                hard_mode,
                colourblind_mode,
                save,
            ),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @settings.command(name="tracking")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings_tracking(self, ctx: Context) -> None:
        """Choose what Fishie saves and who can see it."""
        view = await self.privacy_settings_view(ctx)
        await ctx.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @settings.command(name="restore", extras={"usage": "", "hide_params": ("server",)})
    @app_commands.describe(server="Restore this server's data instead of your own (Manage Server required).")
    async def settings_restore(self, ctx: Context, server: bool = False) -> None:
        """Restore data you deleted in the last 31 days."""
        if server:
            if ctx.guild is None or not isinstance(ctx.author, discord.Member) or not ctx.author.guild_permissions.manage_guild:
                raise commands.BadArgument("You need Manage Server in this server to restore its data.")
            subject, scope = ctx.guild.id, "guild"
        else:
            subject, scope = ctx.author.id, "user"
        result = await restore(self.bot.pool, subject, scope=scope, bot=self.bot)
        text = f"Restored {plural(result['restored']):entry|entries}." if result["restored"] else "Nothing restored."
        if result["skipped"]:
            text += f" Kept {plural(result['skipped']):newer entry|newer entries}."
        if result["pending"]:
            text += f" Still pending: {result['pending']:,}."
        await ctx.send(text, ephemeral=ctx.interaction is not None, allowed_mentions=discord.AllowedMentions.none())

    @settings.group(name="delete", fallback="info", invoke_without_command=True)
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings_delete(self, ctx: Context) -> None:
        """See how to delete or restore your data."""
        text = (
            "## Delete saved data\n"
            "One entry: `/settings delete entry`\n"
            "One category: `/settings delete log`\n"
            "Your account: `/settings delete account`\n\n"
            f"{RESTORE_NOTICE}"
        )
        view = discord.ui.LayoutView(timeout=300)
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(text),
                accent_color=ctx.bot.embedcolor,
            )
        )
        await ctx.send(
            view=view,
            ephemeral=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @staticmethod
    def _delete_category(category: str | None) -> str | None:
        if category is None:
            return None
        normalized = category.strip().casefold().replace("_", "-")
        normalized = _DELETE_ALIASES.get(normalized, normalized)
        return normalized if normalized in _DELETE_SPECS else None

    async def _delete_id_choices(
        self,
        interaction: discord.Interaction,
        current: str,
        category: str,
    ) -> list[app_commands.Choice[int]]:
        query = str(current or "").strip().casefold()
        choices: list[app_commands.Choice[int]] = []
        seen = set()
        for table, scope in _entry_specs(category):
            # Two append-only logs have no id. Microseconds fit Discord's
            # integer range and allow indexed timestamp lookups on selection.
            dated = table in _DATED_LOGS
            key = "created_at" if dated else "id"
            identifier = "(extract(epoch FROM created_at)*1000000)::bigint" if dated else "id"
            rows = await self.bot.pool.fetch(
                f"SELECT {_ENTRY_PREVIEWS[table][1]}, {identifier} AS entry_id FROM {table} "
                f"WHERE {scope} AND {key} IS NOT NULL ORDER BY {key} DESC LIMIT 100",
                interaction.user.id,
            )
            for row in rows:
                record_id = row["entry_id"]
                label = _entry_label(table, row)
                if record_id in seen or (
                    query and query not in str(record_id) and query not in label.casefold()
                ):
                    continue
                seen.add(record_id)
                choices.append(app_commands.Choice(name=label, value=record_id))
                if len(choices) >= 25:
                    return choices
        return choices

    async def _has_delete_data(
        self, subject_id: int, targets: tuple[tuple[str, str], ...]
    ) -> bool:
        # Only the live user/server allowlists supply these identifiers.
        predicates = " OR ".join(
            f"EXISTS (SELECT FROM {table} WHERE {column} = $1)"
            for table, column in targets
        )
        return await self.bot.pool.fetchval(f"SELECT {predicates}", subject_id)

    async def _delete_user_category(self, user_id: int, category: str) -> None:
        if category == "games":
            await flush_click_history(self.bot, user_id)
        async with deletion(self.bot.pool, user_id, bot=self.bot) as conn:
            if category == "status":
                await delete_statuses(conn, user_id)
                return
            if category == "currency":
                await self.bot.currency._locked_wallet(conn, user_id)
                await ensure_wagers_settled(conn, user_id)
            seen: set[tuple[str, str]] = set()
            for table, column in _DELETE_SPECS[category]:
                # Some game/reaction tables identify a user through two columns;
                # deleting each predicate is intentional, but avoid duplicate SQL
                # when an alias appears more than once in a category.
                key = (table, column)
                if key in seen:
                    continue
                seen.add(key)
                await conn.execute(
                    f"DELETE FROM {table} WHERE {column} = $1", user_id
                )
            if category == "reactions":
                await conn.execute(
                    "DELETE FROM reaction_tracking WHERE user_id = $1", user_id
                )
            elif category == "messages":
                await conn.execute(
                    "DELETE FROM message_tracking WHERE user_id = $1", user_id
                )

    async def _confirm_delete_category(self, ctx: Context, category: str) -> None:
        if category == "currency":
            try:
                await ensure_wagers_settled(self.bot.pool, ctx.author.id)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
        elif category == "games":
            await flush_click_history(self.bot, ctx.author.id)
        if not await self._has_delete_data(ctx.author.id, _DELETE_SPECS[category]):
            await ctx.send(
                "Nothing to delete.",
                ephemeral=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        questions = {
            "games": "Delete your game history, click totals and Click Reef progress?",
            "currency": "Delete your wallet balance, lottery tickets and currency history?",
            "messages": "Delete your saved messages and turn off message tracking?",
            "reactions": "Delete your reaction history and turn off reaction tracking?",
            "xp": "Delete your XP and message counts?",
        }
        labels = {_DELETE_ALIASES.get(key, key): label for label, key in _DELETE_CATEGORY_OPTIONS}
        label = labels.get(category, TRACKING_CATEGORY_LABELS.get(category, category))
        question = questions.get(category, f"Delete all your saved data for **{label}**?")
        prompt = await ctx.prompt(
            f"{question}\n{RESTORE_NOTICE}",
            confirm_label="Delete",
            ephemeral=ctx.interaction is not None,
            delete_after=False,
        )
        if not prompt:
            await ctx.send("Cancelled.", ephemeral=True)
            return
        await prompt.edit(content="Deleting…", view=None)
        try:
            await self._delete_user_category(ctx.author.id, category)
        except ValueError as error:
            if category != "currency":
                raise
            # A wager may have started while the confirmation was open.
            await prompt.edit(content=str(error))
            return
        await prompt.edit(content=f"Deleted. {RESTORE_NOTICE}")

    @settings_delete.command(name="account")
    async def settings_delete_account(self, ctx: Context) -> None:
        """Delete your Fishie account. You have 31 days to restore it."""
        await self.settings_delete_all(ctx)

    @settings_delete.command(name="log")
    @app_commands.describe(category="What to delete.")
    @app_commands.choices(category=_LOG_CHOICES)
    async def settings_delete_log(self, ctx: Context, category: str) -> None:
        """Delete one category of saved data."""
        if not self._delete_category(category):
            raise commands.BadArgument("Choose a category in `/settings delete log`.")
        await self.settings_delete_all(ctx, category)

    @settings_delete.command(name="entry")
    @app_commands.describe(category="Type of history.", id="Choose a saved entry.")
    @app_commands.choices(category=_ENTRY_CHOICES)
    async def settings_delete_entry(self, ctx: Context, category: str, id: int) -> None:
        """Delete one saved entry."""
        selected = self._delete_category(category)
        if not selected or selected in {"messages", "voice"}:
            raise commands.BadArgument("Choose a category in `/settings delete entry`.")
        await self._delete_single_record(ctx, selected, id)

    @settings_delete_entry.autocomplete("id")
    async def settings_delete_entry_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[int]]:
        category = self._delete_category(interaction.namespace.category)
        if not category or category in {"messages", "voice"}:
            return []
        return await self._delete_id_choices(interaction, current, category)

    @settings_delete.command(name="all")
    @app_commands.describe(
        category="Optional category to delete instead of everything."
    )
    async def settings_delete_all(
        self, ctx: Context, category: str | None = None
    ) -> None:
        """Delete a category, or your whole account if you leave it blank."""
        selected = self._delete_category(category)
        if category and selected is None:
            raise commands.BadArgument(
                "Unknown category. Choose one in `/settings delete log`."
            )
        if selected is None:
            prompt = await ctx.prompt(
                "Delete your Fishie account, wallet, inventory, account links, settings and history?\n"
                "You'll be signed out. Your data is hidden now and deleted permanently after 31 days.\n"
                "To prevent repeat claims, we keep a birthday reward check for one year after you claim it.",
                confirm_label="Delete account",
                ephemeral=ctx.interaction is not None, delete_after=False,
            )
            if not prompt:
                return
            try:
                await delete_account(self.bot, ctx.author.id)
            except ValueError as error:
                raise commands.BadArgument(str(error)) from error
            await prompt.edit(content=f"Account hidden. {RESTORE_NOTICE}", view=None)
            return
        await self._confirm_delete_category(ctx, selected)

    async def _delete_single_record(
        self, ctx: Context, category: str, record_id: int
    ) -> None:
        if not 0 < record_id < 2**63:
            raise commands.BadArgument("Choose a saved entry in `/settings delete entry`.")
        matches = {}
        for table, scope in _entry_specs(category):
            if table in _DATED_LOGS:
                try:
                    key = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=record_id)
                except OverflowError:
                    continue
                predicate = "created_at = $2"
            else:
                key = record_id
                predicate = "id = $2::bigint"
            rows = await self.bot.pool.fetch(
                f"SELECT {_ENTRY_PREVIEWS[table][1]}, ctid::text AS location, xmin::text AS version FROM {table} "
                f"WHERE {scope} AND {predicate} LIMIT 26",
                ctx.author.id, key,
            )
            for row in rows:
                matches[table, row["location"]] = (table, scope, predicate, key, row)
        if not matches:
            await ctx.send("Entry not found.", ephemeral=True)
            return
        if len(matches) > 25:
            raise commands.BadArgument("Too many matching entries. Nothing was deleted.")

        def label(match):
            return _entry_label(match[0], match[-1])

        match = await ctx.disambiguate(
            list(matches.values()), label, ephemeral=ctx.interaction is not None
        )
        table, scope, predicate, key, row = match
        name = discord.utils.escape_markdown(label(match))
        prompt = await ctx.prompt(
            f"Delete **{name}**?\n{RESTORE_NOTICE}",
            confirm_label="Delete",
            ephemeral=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
            delete_after=False,
        )
        if not prompt:
            await ctx.send("Cancelled.", ephemeral=True)
            return
        # The same id can exist in several tables. Match the exact previewed
        # row and version as well as its owner, even if it changed mid-prompt.
        async with deletion(self.bot.pool, ctx.author.id, bot=self.bot) as conn:
            where = f"{scope} AND {predicate} AND ctid::text = $3 AND xmin::text = $4"
            args = (ctx.author.id, key, row["location"], row["version"])
            if category == "status":
                locked = await conn.fetchval(
                    f"SELECT 1 FROM {table} WHERE {where} FOR UPDATE", *args
                )
                removed = locked and await delete_statuses(
                    conn, ctx.author.id, record_id, source=table
                )
            else:
                removed = await conn.fetchval(
                    f"DELETE FROM {table} WHERE {where} RETURNING 1", *args
                )
        result = f"Deleted. {RESTORE_NOTICE}" if removed else "That entry changed. Nothing was deleted."
        await prompt.edit(content=result, view=None)

    @settings_delete.command(name="avatar")
    @app_commands.describe(id="ID of the saved avatar to remove.")
    async def settings_delete_avatar(self, ctx: Context, id: int) -> None:
        """Delete one avatar entry."""
        await self._delete_single_record(ctx, "avatar", id)

    @settings_delete.command(name="username")
    @app_commands.describe(id="Choose a saved username entry.")
    async def settings_delete_username(self, ctx: Context, id: int) -> None:
        """Delete one username entry."""
        await self._delete_single_record(ctx, "username", id)

    @settings_delete.command(name="display-name", aliases=("display",))
    @app_commands.describe(id="Choose a saved display name entry.")
    async def settings_delete_display(self, ctx: Context, id: int) -> None:
        """Delete one display name entry."""
        await self._delete_single_record(ctx, "display_name", id)

    @settings_delete.command(name="nickname")
    @app_commands.describe(id="Choose a saved nickname entry.")
    async def settings_delete_nickname(self, ctx: Context, id: int) -> None:
        """Delete one nickname entry."""
        await self._delete_single_record(ctx, "nickname", id)

    @settings_delete.command(name="servertag", aliases=("stag", "tag"))
    @app_commands.describe(id="Choose a saved server tag entry.")
    async def settings_delete_servertag(self, ctx: Context, id: int) -> None:
        """Delete one server tag entry."""
        await self._delete_single_record(ctx, "servertag", id)

    @settings_delete.command(name="discriminator", aliases=("discrim",))
    @app_commands.describe(id="Choose a saved discriminator entry.")
    async def settings_delete_discriminator(self, ctx: Context, id: int) -> None:
        """Delete one discriminator entry."""
        await self._delete_single_record(ctx, "discriminators", id)

    @settings_delete.command(name="joins", aliases=("join",))
    @app_commands.describe(id="Choose a saved server join entry.")
    async def settings_delete_joins(self, ctx: Context, id: int) -> None:
        """Delete one server join entry."""
        await self._delete_single_record(ctx, "joins", id)

    @settings_delete.command(name="status")
    @app_commands.describe(id="Choose a saved status entry.")
    async def settings_delete_status(self, ctx: Context, id: int) -> None:
        """Delete one status entry."""
        await self._delete_single_record(ctx, "status", id)

    @settings_delete.command(name="pokemon")
    @app_commands.describe(id="Choose a saved Pokémon entry.")
    async def settings_delete_pokemon(self, ctx: Context, id: int) -> None:
        """Delete one Pokémon solve entry."""
        await self._delete_single_record(ctx, "pokemon", id)

    @settings_delete.command(name="corn")
    @app_commands.describe(id="Choose a saved corn reaction entry.")
    async def settings_delete_corn(self, ctx: Context, id: int) -> None:
        """Delete one corn reaction entry."""
        await self._delete_single_record(ctx, "corn", id)

    @settings_delete.command(name="reaction", aliases=("reactions",))
    @app_commands.describe(id="Choose a saved reaction entry.")
    async def settings_delete_reaction(self, ctx: Context, id: int) -> None:
        """Delete one reaction entry."""
        await self._delete_single_record(ctx, "reactions", id)

    @settings_delete.command(name="game", aliases=("games",))
    @app_commands.describe(id="Choose a saved game entry.")
    async def settings_delete_game(self, ctx: Context, id: int) -> None:
        """Delete one saved game."""
        await self._delete_single_record(ctx, "games", id)

    @settings_delete.command(name="xp")
    @app_commands.describe(id="Choose a saved XP entry.")
    async def settings_delete_xp(self, ctx: Context, id: int) -> None:
        """Delete one XP entry."""
        await self._delete_single_record(ctx, "xp", id)

    @settings_delete.command(name="commands", aliases=("command",))
    @app_commands.describe(id="Choose a saved command log entry.")
    async def settings_delete_commands(self, ctx: Context, id: int) -> None:
        """Delete one command entry."""
        await self._delete_single_record(ctx, "commands", id)

    @settings_delete.command(name="emoji")
    @app_commands.describe(id="Choose a saved emoji statistics entry.")
    async def settings_delete_emoji(self, ctx: Context, id: int) -> None:
        """Delete one emoji entry."""
        await self._delete_single_record(ctx, "emoji", id)

    @settings_delete.command(name="downloads", aliases=("download",))
    @app_commands.describe(id="Choose a saved download entry.")
    async def settings_delete_downloads(self, ctx: Context, id: int) -> None:
        """Delete one download entry."""
        await self._delete_single_record(ctx, "downloads", id)

    @settings_delete.command(name="currency")
    @app_commands.describe(id="Choose a saved currency entry.")
    async def settings_delete_currency(self, ctx: Context, id: int) -> None:
        """Delete one currency entry."""
        await self._delete_single_record(ctx, "currency", id)

    @settings.command(name="accounts")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings_accounts(self, ctx: Context) -> None:
        """Connect or manage your external accounts."""
        from extensions.settings import send_accounts

        await send_accounts(ctx)

    @settings.command(name="anilist")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def settings_anilist(self, ctx: Context) -> None:
        """Choose whether AniList profiles open on anime, manga, or characters."""
        from extensions.anime import send_anilist_settings

        await send_anilist_settings(ctx, ephemeral=ctx.interaction is not None)

    @settings.group(name="server", fallback="view", invoke_without_command=True)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_server(self, ctx: GuildContext) -> None:
        """Manage server tracking and automation channels."""
        if ctx.invoked_subcommand is not None:
            return
        await self._send_server_settings_panel(ctx)

    @settings_server.command(name="restore")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_server_restore(self, ctx: GuildContext) -> None:
        """Restore server data deleted in the last 31 days."""
        await self.settings_restore(ctx, server=True)

    @settings_server.command(name="auto-download")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_auto_download(self, ctx: GuildContext) -> None:
        """Choose, change or remove the automatic download channel."""
        await self._edit_server_destination(ctx, "auto_download")

    @settings_server.command(name="auto-upload")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_auto_upload(self, ctx: GuildContext) -> None:
        """Choose the upload channel and media filters."""
        await self._edit_server_destination(ctx, "auto_upload")

    @settings_server.command(name="poketwo")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_poketwo(self, ctx: GuildContext) -> None:
        """Choose or remove the Pokétwo auto-solving channel."""
        await self._edit_server_destination(ctx, "poketwo")

    @settings_server.command(name="dehoist")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_dehoist(self, ctx: GuildContext) -> None:
        """Manage automatic nickname dehoisting."""
        await self.settings_server_manage(ctx, "dehoist")

    @settings_server.command(name="clownboard")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_clownboard(self, ctx: GuildContext) -> None:
        """Manage the server clownboard."""
        await self.settings_server_manage(ctx, "clownboard")

    @settings_server.command(name="pinboard")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_pinboard(self, ctx: GuildContext) -> None:
        """Manage the server pinboard."""
        await self.settings_server_manage(ctx, "pinboard")

    @settings_server.command(name="custom-role")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def config_custom_role(self, ctx: GuildContext) -> None:
        """View custom role setup options."""
        await self.settings_server_manage(ctx, "custom-role")

    @settings_server.command(name="honeypot")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @commands.has_guild_permissions(manage_channels=True, ban_members=True)
    @app_commands.describe(
        action="Manage a honeypot or set up an additional channel.",
        channel="The honeypot to manage, or the channel to enable for setup.",
        destination="Where to move the selected honeypot and its warning.",
    )
    async def config_honeypot(
        self, ctx: GuildContext,
        action: Literal["edit", "list", "setup", "move", "disable"] = "edit",
        channel: discord.TextChannel | None = None,
        destination: discord.TextChannel | None = None,
    ) -> None:
        """Manage honeypot channels and customize their warnings."""
        from extensions.moderation.honeypot import show_honeypots

        await show_honeypots(ctx, action, channel, destination)

    @settings_server.command(name="snipe")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.describe(history="Type of message history.", action="Enable or disable tracking.")
    async def config_snipe(
        self, ctx: GuildContext, history: Literal["deleted", "edited"], action: Literal["enable", "disable"]
    ) -> None:
        """Enable or disable deleted or edited message history."""
        kind = "snipe" if history == "deleted" else "editsnipe"
        await self.settings_server_manage(ctx, kind, arguments=action)

    @settings_server.command(name="manage", extras={"usage": "<feature> [arguments]"})
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    @app_commands.describe(
        feature=(
            "Feature to manage (clownboard, pinboard, dehoist, custom-role, "
            "snipe, editsnipe, honeypot, or an automation setting)."
        ),
        arguments="Optional arguments for the selected feature.",
    )
    async def settings_server_manage(
        self,
        ctx: GuildContext,
        feature: str | None = None,
        *,
        arguments: str | None = None,
    ) -> None:
        """Manage a server feature by name or open the settings panel."""
        if not feature:
            await self._send_server_settings_panel(ctx)
            return

        kind = feature.casefold().strip().replace("_", "-")
        # These settings already share the channel/media picker implementation
        # used by ``settings server`` and ``settings edit``.
        if kind == "honeypot":
            from extensions.moderation.honeypot import show_honeypots

            await show_honeypots(ctx, (arguments or "manage").strip().casefold())
            return

        destination_kinds = {
            "auto-download": "auto_download",
            "auto-downloads": "auto_download",
            "auto-upload": "auto_upload",
            "auto-uploads": "auto_upload",
            "hourly-posts": "hourly_posts",
            "hourly": "hourly_posts",
            "auto-reactions": "auto_reactions",
            "auto-reaction": "auto_reactions",
            "reactions": "auto_reactions",
            "poketwo": "poketwo",
            "auto-solve": "poketwo",
            "autosolve": "poketwo",
        }
        if kind in destination_kinds:
            await self._edit_server_destination(ctx, destination_kinds[kind])
            return

        # The feature cogs expose their existing setup/info helpers.  Calling
        # those helpers keeps the text commands unchanged while providing an
        # app-command entry point under the server management group.
        if kind in {"clownboard", "starboard"}:
            boards = self.bot.get_cog("Boards") or self.bot.get_cog("Discord")
            send_board = getattr(boards, "_send_board", None)
            if send_board is None:
                raise commands.BadArgument("Board management is unavailable right now.")
            await send_board(ctx, kind)
            return

        if kind == "pinboard":
            if not ctx.author.guild_permissions.manage_channels:
                raise commands.MissingPermissions(["manage_channels"])
            pinboard = self.bot.get_cog("Pinboard") or self.bot.get_cog("Discord")
            command = getattr(pinboard, "pinboard", None)
            callback = getattr(command, "callback", None)
            if callback is None:
                raise commands.BadArgument(
                    "Pinboard management is unavailable right now."
                )
            await callback(pinboard, ctx)
            return

        moderation = self.bot.get_cog("Moderation")
        if moderation is None:
            raise commands.BadArgument(
                "Moderation management is unavailable right now."
            )

        if kind == "dehoist":
            callback = getattr(getattr(moderation, "dehoist", None), "callback", None)
            if callback is None:
                raise commands.BadArgument(
                    "Dehoist management is unavailable right now."
                )
            await callback(moderation, ctx)
            return

        if kind in {"snipe", "editsnipe", "esnipe"}:
            base_name = kind if kind != "esnipe" else "editsnipe"
            command = getattr(moderation, base_name, None)
            action = (arguments or "").strip().casefold()
            if action in {"enable", "disable"}:
                command = getattr(moderation, f"{base_name}_{action}", None)
            callback = getattr(command, "callback", None)
            if callback is None:
                raise commands.BadArgument("Snipe management is unavailable right now.")
            await callback(moderation, ctx)
            return

        if kind in {
            "custom-role",
            "customrole",
            "booster-role",
            "boosterole",
            "user-role",
            "userrole",
        }:
            if not ctx.author.guild_permissions.manage_roles:
                raise commands.MissingPermissions(["manage_roles"])
            callback = getattr(
                getattr(moderation, "custom_role", None), "callback", None
            )
            if callback is None:
                raise commands.BadArgument(
                    "Custom-role management is unavailable right now."
                )
            # The detailed custom-role actions remain available through the
            # text command.  The app path opens its help/setup response rather
            # than attempting to bypass discord.py's converters.
            await callback(moderation, ctx)
            return

        raise commands.BadArgument(
            "Unknown feature. Choose clownboard, pinboard, dehoist, custom-role, "
            "snipe, editsnipe, honeypot, auto-downloads, auto-upload, "
            "hourly-posts, auto-reactions, or poketwo."
        )

    @settings_server.command(name="tracking")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_server_tracking(self, ctx: GuildContext) -> None:
        """Choose what Fishie saves for this server."""
        saved = await guild_preferences(self.bot.pool, ctx.guild.id)
        await ctx.send(
            view=GuildTrackingSettingsView(
                ctx,
                tracking_enabled=saved["tracking_enabled"],
                history_public=saved["history_public"],
                opted_out=set(saved["items"]),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @settings_server.command(name="delete")
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    @app_commands.describe(category="Which saved server data to remove after confirmation.")
    @app_commands.choices(category=[
        app_commands.Choice(name=label, value=value)
        for label, value in _SERVER_DELETE_CATEGORY_OPTIONS
    ])
    async def settings_server_delete(
        self, ctx: GuildContext, category: str | None = None
    ) -> None:
        """Review and delete a category of server data, or all server data."""
        if category:
            await self.settings_server_delete_all(ctx, category)
            return
        text = (
            "## Delete server data\n"
            "Choose a category or all server data in `/config data delete`.\n"
            "Restore within 31 days with `/config data restore`."
        )
        view = discord.ui.LayoutView(timeout=300)
        view.add_item(
            discord.ui.Container(
                discord.ui.TextDisplay(text),
                accent_color=ctx.bot.embedcolor,
            )
        )
        await ctx.send(
            view=view,
            ephemeral=ctx.interaction is not None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _delete_server_category(self, guild_id: int, category: str) -> None:
        async with deletion(
            self.bot.pool, guild_id, scope="guild", full=category == "all", bot=self.bot
        ) as conn:
            for table, column in _SERVER_DELETE_SPECS[category]:
                await conn.execute(
                    f"DELETE FROM {table} WHERE {column} = $1", guild_id
                )
            if category == "all":
                # Settings are configuration rather than history, but removing
                # them here leaves the server in a clean state and matches the
                # existing website's guild-data deletion endpoint.
                for table in (
                    "guild_settings",
                    "guild_opted_out",
                    "guild_auto_reaction_channels",
                    "guild_hourly_posts",
                    "honeypot_channels",
                    "guild_log_channels",
                ):
                    await conn.execute(
                        f"DELETE FROM {table} WHERE guild_id = $1", guild_id
                    )

    async def settings_server_delete_all(
        self, ctx: GuildContext, category: str | None = None
    ) -> None:
        """Review and delete all saved data for this server."""
        normalized = (category or "all").strip().casefold().replace("_", "-")
        if normalized not in _SERVER_DELETE_SPECS:
            raise commands.BadArgument(
                "Unknown category. Choose one in `/config data delete`."
            )
        if not await self._has_delete_data(ctx.guild.id, _SERVER_DELETE_SPECS[normalized]):
            await ctx.send(
                "Nothing to delete.",
                ephemeral=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        server = discord.utils.escape_markdown(ctx.guild.name)
        labels = {key: label for label, key in _SERVER_DELETE_CATEGORY_OPTIONS}
        question = (
            f"Delete all saved data for **{server}**? This also resets Fishie's settings, automations and log channels."
            if normalized == "all"
            else f"Delete **{labels.get(normalized, normalized.title())}** for **{server}**?"
        )
        notice = "Restore within 31 days with `/config data restore`."
        prompt = await ctx.prompt(
            f"{question}\n{notice}",
            confirm_label="Delete",
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
            delete_after=False,
        )
        if not prompt:
            await ctx.send("Cancelled.", ephemeral=True)
            return
        # The confirmation view can stay open while the administrator's
        # permissions change. Re-check the live member before any destructive
        # database operation rather than relying only on the command decorator.
        member = ctx.guild.get_member(ctx.author.id)
        if not member or not (
            getattr(ctx.guild, "owner_id", None) == member.id
            or bool(
                getattr(
                    getattr(member, "guild_permissions", None), "manage_guild", False
                )
            )
        ):
            await prompt.edit(
                content="You no longer have Manage Server permission; no data was deleted.",
                view=None,
            )
            return
        await prompt.edit(content="Deleting saved server data…", view=None)
        await self._delete_server_category(ctx.guild.id, normalized)
        await prompt.edit(content=f"Deleted. {notice}")

    @settings.command(
        name="hourly-posts",
        aliases=("hourly", "hourlyposts", "autoposts"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_hourly_posts(self, ctx: GuildContext) -> None:
        """Set up hourly library posts, media filters, and repeat interval."""
        await self._edit_server_destination(ctx, "hourly_posts")

    @settings.command(name="honeypot", aliases=("honey-pot",), with_app_command=False)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_honeypot(self, ctx: GuildContext) -> None:
        """Set up or edit the honeypot channel and warning message."""
        await self._edit_server_destination(ctx, "honeypot")

    @settings.command(
        name="auto-reactions",
        aliases=("auto-reaction", "reactions", "autoreactions"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_auto_reactions(self, ctx: GuildContext) -> None:
        """Enable, disable, or scope automatic reactions to selected channels."""
        await self._edit_server_destination(ctx, "auto_reactions")

    @settings.group(name="edit", invoke_without_command=True, with_app_command=False)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    @app_commands.allowed_installs(guilds=True)
    @app_commands.allowed_contexts(guilds=True)
    async def settings_edit(self, ctx: GuildContext) -> None:
        """Edit a server automation destination or its filters."""
        await self._send_server_settings_panel(ctx)

    async def _send_server_settings_panel(self, ctx: GuildContext) -> None:
        from .server import ServerSettingsView

        view = await ServerSettingsView.create(ctx)
        view.message = await ctx.send(
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    async def _edit_server_destination(self, ctx: GuildContext, kind: str) -> None:
        if kind == "honeypot":
            from extensions.moderation.honeypot import show_honeypots

            await show_honeypots(ctx)
            return

        from .server import (
            ServerSettingsView,
            _AutoReactionChannelsView,
            _ServerChannelPicker,
            _ServerMediaView,
        )

        view = await ServerSettingsView.create(ctx)
        if kind == "auto_reactions":
            target: AuthorLayoutView = _AutoReactionChannelsView(view)
        elif kind in {"auto_upload", "hourly_posts"} and view.values.get(kind):
            target: AuthorLayoutView = _ServerMediaView(view, kind)
        else:
            target = _ServerChannelPicker(view, kind)
        target.message = await ctx.send(
            view=target,
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @settings_edit.command(
        name="auto-downloads",
        aliases=("auto-download", "autodownload"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_auto_downloads(self, ctx: GuildContext) -> None:
        """Set, move, or disable the automatic download channel."""
        await self._edit_server_destination(ctx, "auto_download")

    @settings_edit.command(
        name="auto-upload",
        aliases=("auto-uploads", "autoupload", "uploads"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_auto_upload(self, ctx: GuildContext) -> None:
        """Set, move, or filter the automatic upload channel."""
        await self._edit_server_destination(ctx, "auto_upload")

    @settings_edit.command(
        name="hourly-posts",
        aliases=("hourly", "hourlyposts", "autoposts"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_hourly_posts(self, ctx: GuildContext) -> None:
        """Set, move, or edit the hourly-post interval and media filters."""
        await self._edit_server_destination(ctx, "hourly_posts")

    @settings_edit.command(name="pinboard", with_app_command=False)
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_pinboard(self, ctx: GuildContext) -> None:
        """Set, move, or disable the pinboard channel."""
        await self._edit_server_destination(ctx, "pinboard")

    @settings_edit.command(
        name="honeypot", aliases=("honey-pot",), with_app_command=False
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_honeypot(self, ctx: GuildContext) -> None:
        """Set, move, or disable the honeypot channel."""
        await self._edit_server_destination(ctx, "honeypot")

    @settings_edit.command(
        name="auto-reactions",
        aliases=("auto-reaction", "reactions"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_auto_reactions(self, ctx: GuildContext) -> None:
        """Set, move, or disable the automatic reaction channel."""
        await self._edit_server_destination(ctx, "auto_reactions")

    @settings_edit.command(
        name="poketwo",
        aliases=("auto-solve", "autosolve"),
        with_app_command=False,
    )
    @commands.guild_only()
    @commands.has_guild_permissions(manage_guild=True)
    async def settings_edit_poketwo(self, ctx: GuildContext) -> None:
        """Set, move, or disable the Pokétwo auto-solving channel."""
        await self._edit_server_destination(ctx, "poketwo")

    @commands.hybrid_group(
        name="tracking",
        aliases=("logging",),
        extras={"disable_exempt": "server"},
        fallback="user",
    )
    async def logging(self, ctx: Context):
        """Choose what Fishie saves and who can see it."""
        await ctx.send(
            view=await self.privacy_settings_view(ctx),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @logging.command(name="messages", aliases=("message",))
    async def logging_messages(self, ctx: Context) -> None:
        """Manage your private message history."""
        await ctx.send(
            view=MessageTrackingView(ctx),
            allowed_mentions=discord.AllowedMentions.none(),
            ephemeral=ctx.interaction is not None,
        )

    @logging.command(name="reactions", aliases=("reaction",))
    async def logging_reactions(self, ctx: Context) -> None:
        """Manage reaction tracking."""
        enabled = self.bot.db_cache.reaction_tracking_enabled(ctx.author.id)
        await ctx.send(
            view=ReactionTrackingView(ctx, enabled),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @logging.command(name="guild", aliases=("server",))
    @commands.guild_only()
    @commands.has_guild_permissions(administrator=True)
    async def logging_server(self, ctx: GuildContext):
        """Manage tracking for the server."""
        sql = """SELECT * FROM guild_opted_out WHERE guild_id = $1"""
        records = await self.bot.pool.fetchrow(sql, ctx.guild.id)
        data = {
            "name": ["Name tracking", "\U0001f7e2"],
            "icon": ["Icon tracking", "\U0001f7e2"],
            "emoji": ["Emoji statistics tracking", "\U0001f7e2"],
        }

        if bool(records):
            for item in records["items"]:
                if data.get(item):
                    data.update({item: [data[item][0], "\U0001f534"]})

        await ctx.send(
            view=DropdownView(
                ctx,
                data,
                guild_id=ctx.guild.id,
                intro=(
                    "## Server tracking settings\n"
                    "Choose a category to enable or disable its tracking.\n\n"
                    "Manage these settings on the [website](https://crygup.com/discord?tab=settings)."
                ),
            ),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @commands.hybrid_group(
        name="tracking-delete",
        aliases=("logging-delete",),
        extras={"disable_exempt": "server"},
        fallback="info",
        hidden=True,
        with_app_command=False,
    )
    async def logging_delete(self, ctx: Context, data: str | None = None):
        """Legacy text-only alias for ``settings delete``.

        The app command was replaced by ``/settings delete``; keeping this
        hidden text group avoids breaking old bookmarks while ensuring there
        is no duplicate top-level slash command.
        """
        await ctx.send(
            "Use `fish settings delete` to manage your data.",
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @logging_delete.command(name="reactions", aliases=("reaction",), hidden=True)
    @app_commands.describe(emoji="Unicode emoji, custom emoji, or custom emoji ID.")
    async def logging_delete_reactions(self, ctx: Context, emoji: str) -> None:
        """Delete your saved reaction rows for one emoji."""
        emoji_id: int | None = None
        is_unicode = True
        emoji_name = emoji.strip()
        match = re.fullmatch(r"<a?:([A-Za-z0-9_~]+):(\d+)>", emoji_name)
        if match:
            emoji_name = match.group(1)
            emoji_id = int(match.group(2))
            is_unicode = False
        elif emoji_name.isdigit():
            emoji_id = int(emoji_name)
            is_unicode = False
            emoji_name = ""
        elif ctx.guild is not None:
            for candidate in ctx.guild.emojis:
                if (
                    candidate.name
                    and candidate.name.casefold() == emoji_name.casefold()
                ):
                    emoji_name = candidate.name
                    emoji_id = candidate.id
                    is_unicode = False
                    break

        label = emoji_name or str(emoji_id)
        msg = await ctx.prompt(
            f"Delete your reaction history for {label}? {RESTORE_NOTICE}",
            ephemeral=True,
            delete_after=False,
        )
        if not msg:
            await ctx.send("Cancelled.", ephemeral=True)
            return

        await msg.edit(content="Deleting…", view=None)
        async with deletion(self.bot.pool, ctx.author.id) as conn:
            if emoji_id is None:
                deleted = await conn.execute(
                    "DELETE FROM reaction_logs WHERE (giver_id = $1 OR receiver_id = $1) "
                    "AND emoji_name = $2 AND unicode = $3",
                    ctx.author.id,
                    emoji_name,
                    is_unicode,
                )
            else:
                deleted = await conn.execute(
                    "DELETE FROM reaction_logs WHERE (giver_id = $1 OR receiver_id = $1) "
                    "AND emoji_id = $2 AND unicode = FALSE",
                    ctx.author.id,
                    emoji_id,
                )
        count = deleted.rsplit(" ", 1)[-1]
        await msg.edit(content=f"Deleted {plural(int(count)):reaction} for {label}.")

    # Keep old prefix routes (including disabled-command names) notice-only.
    @logging_delete.command(name="avatar", hidden=True)
    async def ldelete_avatar(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="username", hidden=True)
    async def ldelete_username(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="nickname", hidden=True)
    async def ldelete_nickname(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="display_name", hidden=True)
    async def ldelete_display(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="servertag", aliases=("stag", "tag"), hidden=True)
    async def ldelete_server_tag(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="discriminators", hidden=True)
    async def ldelete_discrim(self, ctx: Context) -> None:
        await self.logging_delete(ctx)

    @logging_delete.command(name="joins", hidden=True)
    async def ldelete_join(self, ctx: Context) -> None:
        await self.logging_delete(ctx)
