from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from logging import Logger
from typing import TYPE_CHECKING, Any

import asyncpg

from services.privacy.visibility import HISTORY_CATEGORIES

if TYPE_CHECKING:
    from .bot import Fishie

REPUTATION_BONUS_USER_ID = 766953372309127168
REPUTATION_BONUS_GUILD_ID = 848507662437449750

BOARD_TYPES = frozenset({"starboard", "clownboard"})
BOARD_BLOCK_TARGET_TYPES = frozenset({"user", "channel"})
DEFAULT_BOARD_EMOJIS = {"starboard": "⭐", "clownboard": "🤡"}


def guild_category(item: str) -> str:
    """Normalize plural category keys saved by older website settings."""
    return item[:-1] if item in {"avatars", "icons", "names"} else item


def _normalize_user_color(value: Any) -> str:
    """Normalize a Discord color-like value to a ``#RRGGBB`` string."""

    if isinstance(value, bool):
        raise ValueError("User embed color must be a 24-bit RGB value")
    if hasattr(value, "value") and not isinstance(value, (str, bytes)):
        value = getattr(value, "value")
    if isinstance(value, str):
        text = value.strip().casefold()
        if text.startswith("#"):
            text = text[1:]
        elif text.startswith("0x"):
            text = text[2:]
        if len(text) != 6:
            raise ValueError("User embed color must be six hexadecimal digits")
        try:
            number = int(text, 16)
        except ValueError as exc:
            raise ValueError("User embed color must be hexadecimal") from exc
    else:
        try:
            number = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("User embed color must be a 24-bit RGB value") from exc
    if not 0 <= number <= 0xFFFFFF:
        raise ValueError("User embed color must be a 24-bit RGB value")
    return f"#{number:06X}"


@dataclass(frozen=True, slots=True)
class BoardConfig:
    guild_id: int
    board_type: str
    channel_id: int
    emoji_name: str
    enabled: bool = True
    threshold: int = 3
    allow_nsfw: bool = True
    emoji_id: int | None = None
    emoji_animated: bool = False
    emoji_set_by: int | None = None

    @property
    def emoji_key(self) -> tuple[str, int | str]:
        """Return the stable key used to keep both board emoji distinct."""
        if self.emoji_id is not None:
            return ("custom", self.emoji_id)
        return ("unicode", self.emoji_name)

    @property
    def emoji_display(self) -> str:
        if self.emoji_id is None:
            return self.emoji_name
        prefix = "a" if self.emoji_animated else ""
        return f"<{prefix}:{self.emoji_name}:{self.emoji_id}>"


class db_cache:
    def __init__(self) -> None:
        self.prefixes: dict[int, list[str]] = {}
        self.opted_out: dict[int, list[str]] = {}
        self.auto_downloads: set[int] = set()
        # Channels configured to route media through the review uploader.
        self.auto_uploads: set[int] = set()
        self.auto_upload_media: dict[int, set[str]] = {}
        # Hourly-post destinations are keyed by guild because a guild may
        # have its own destination and media filters.
        self.hourly_posts: dict[int, int] = {}
        self.hourly_post_media: dict[int, set[str]] = {}
        self.hourly_post_intervals: dict[int, int] = {}
        self.hourly_post_next_at: dict[int, datetime] = {}
        self.hourly_post_blocks: dict[int, set[int]] = {}
        self.poketwo_guilds: set[int] = set()
        self.poketwo_channels: dict[int, int] = {}
        self.auto_reaction_guilds: set[int] = set()
        # No entry means a guild-wide rule.
        self.auto_reaction_targets: dict[int, set[int]] = {}
        self.nsfw_covers: set[int] = set()
        self.pinboard: dict[int, int] = {}
        self.lastfm: dict[int, str] = {}
        self.anilist: dict[int, str] = {}
        # Owner-managed userinfo badges.  Keep the source fields available so
        # userinfo can render a custom emoji without reparsing display text.
        self.user_badges: dict[int, list[dict[str, Any]]] = {}
        # The currently equipped purchasable profile colour.  Keep this tiny
        # cache separate from badges/titles so colour changes can be reflected
        # immediately without rebuilding the account cache.
        self.user_colors: dict[int, dict[str, Any]] = {}
        # Starboard and clownboard use the same storage/cache model.  Configs
        # are keyed by guild and board type; block sets are additionally keyed
        # by target type so event checks do not hit PostgreSQL per reaction.
        self.boards: dict[tuple[int, str], BoardConfig] = {}
        self.board_blocks: dict[tuple[int, str, str], set[int]] = {}
        self.disabled_commands: set[tuple[int, str, int]] = set()
        # Owner-managed global command and user blocks.  These are loaded from
        # PostgreSQL at startup so the restrictions remain active after a
        # restart while still being cheap to check for every invocation.
        self.globally_disabled_commands: set[str] = set()
        self.globally_disabled_cogs: set[str] = set()
        self.globally_blocked_users: set[int] = set()
        self.tracking_disabled_users: set[int] = set()
        self.private_history_users: set[int] = set()
        self.history_visibility: dict[int, dict[str, bool]] = {}
        self.game_tracking_disabled_users: set[int] = set()
        # Currency commands persist wallet, wager, and reward history.  Keep
        # a separate opt-out cache so command checks never need a database
        # round-trip and can enforce the setting consistently.
        self.currency_tracking_disabled_users: set[int] = set()
        self.private_game_history_users: set[int] = set()
        self.guild_tracking_disabled: set[int] = set()
        self.private_guild_history: set[int] = set()
        self.reaction_tracking_users: set[int] = set()
        # Presence here means opted in; the value permits historical imports.
        self.message_tracking_users: dict[int, bool] = {}
        # Reputation XP bonuses are loaded once at startup and updated when a
        # new Fishie or Tatsu reputation event is recorded.  Keep source sets
        # per giver so Fishie and Tatsu bonuses can stack independently, as
        # can the user and guild bonuses.
        self.reputation_user_bonus_givers: dict[int, set[str]] = {}
        self.reputation_guild_bonus_givers: dict[int, set[str]] = {}
        self._reputation_user_period: date | None = None
        self._reputation_guild_period: date | None = None

    def remove_user_badge(self, user_id: int, badge_key: str) -> None:
        """Remove one persisted badge from the in-memory startup cache.

        Badge rows can be sold or revoked while the bot is running.  Keeping
        this small cache mutation alongside the other cache helpers prevents a
        stale startup row from being rendered until the next restart.
        """

        entries = self.user_badges.get(int(user_id))
        if not isinstance(entries, list):
            return
        key = str(badge_key)
        entries[:] = [
            entry for entry in entries if str(entry.get("badge_key") or "") != key
        ]
        if not entries:
            self.user_badges.pop(int(user_id), None)

    def set_user_color(
        self,
        user_id: int,
        color_key: str,
        hex_value: Any | None = None,
    ) -> dict[str, Any]:
        """Add or replace one user's equipped profile color.

        ``hex_value`` is optional for callers that only need a raw color; the
        currency service supplies the stable catalog key and resolved value.
        """

        if hex_value is None:
            hex_value = color_key
            color_key = "custom"
        entry = {
            "color_key": str(color_key),
            "hex_value": _normalize_user_color(hex_value),
        }
        self.user_colors[int(user_id)] = entry
        return entry.copy()

    def get_user_color(
        self, user_id: int, default: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        """Return a user's equipped color, or *default* when it is not cached."""

        entry = self.user_colors.get(int(user_id))
        return entry.copy() if entry is not None else default

    def remove_user_color(self, user_id: int) -> dict[str, Any] | None:
        """Remove a user's equipped color, tolerating stale cache entries."""

        return self.user_colors.pop(int(user_id), None)

    def refresh_user_color(
        self,
        user_id: int,
        color_key: str | None,
        hex_value: Any | None = None,
    ) -> dict[str, Any] | None:
        """Refresh one cache entry after a database add/change/remove."""

        if color_key is None:
            return self.remove_user_color(user_id)
        return self.set_user_color(user_id, color_key, hex_value)

    def update_accounts(
        self,
        user_id: int,
        *,
        last_fm: str | None,
        anilist: str | None,
    ) -> None:
        """Synchronize the cached account names for one user."""
        if last_fm:
            self.lastfm[user_id] = str(last_fm)
        else:
            self.lastfm.pop(user_id, None)
        if anilist:
            self.anilist[user_id] = str(anilist)
        else:
            self.anilist.pop(user_id, None)

    # Keep the old method name for extensions that still use it.
    def add_account(self, user_id: int, last_fm: str) -> None:
        self.lastfm[user_id] = last_fm

    def remove_account(self, user_id: int):
        self.lastfm.pop(user_id, None)

    def add_disabled_command(
        self, guild_id: int, command: str, channel_id: int
    ) -> None:
        self.disabled_commands.add((guild_id, command.casefold(), channel_id))

    def remove_disabled_command(
        self, guild_id: int, command: str, channel_id: int
    ) -> None:
        self.disabled_commands.discard((guild_id, command.casefold(), channel_id))

    def add_prefix(self, guild_id: int, prefix: str) -> None:
        prefix = prefix.lower()
        prefixes = self.prefixes.setdefault(guild_id, [])
        if prefix and prefix not in prefixes:
            prefixes.append(prefix)
            # Match "fishy" before "fish", regardless of insertion order.
            prefixes.sort(key=len, reverse=True)

    def remove_prefix(self, guild_id: int, prefix: str) -> None:
        prefixes = self.prefixes.get(guild_id, [])
        if prefix.lower() in prefixes:
            prefixes.remove(prefix.lower())

    def add_pinboard(self, guild_id: int, channel_id: int):
        self.pinboard.update({guild_id: channel_id})

    def remove_pinboard(self, guild_id: int, channel_id: int):
        return self.pinboard.pop(guild_id, None)

    def set_board(
        self,
        guild_id: int,
        board_type: str,
        channel_id: int,
        *,
        enabled: bool = True,
        threshold: int = 3,
        allow_nsfw: bool = True,
        emoji_name: str | None = None,
        emoji_id: int | None = None,
        emoji_animated: bool = False,
        emoji_set_by: int | None = None,
    ) -> BoardConfig:
        """Cache one board configuration and enforce its shared invariants."""
        board_type = board_type.casefold()
        if board_type not in BOARD_TYPES:
            raise ValueError(f"Unknown board type: {board_type}")
        if threshold < 1:
            raise ValueError("Board threshold must be at least 1")
        if emoji_name is None:
            emoji_name = DEFAULT_BOARD_EMOJIS[board_type]
        if not emoji_name:
            raise ValueError("Board emoji name cannot be empty")
        if emoji_id is None and emoji_animated:
            raise ValueError("A Unicode board emoji cannot be animated")

        config = BoardConfig(
            guild_id=int(guild_id),
            board_type=board_type,
            channel_id=int(channel_id),
            emoji_name=emoji_name,
            enabled=bool(enabled),
            threshold=int(threshold),
            allow_nsfw=bool(allow_nsfw),
            emoji_id=int(emoji_id) if emoji_id is not None else None,
            emoji_animated=bool(emoji_animated),
            emoji_set_by=int(emoji_set_by) if emoji_set_by is not None else None,
        )
        if not self.board_emoji_is_available(
            config.guild_id,
            config.board_type,
            config.emoji_name,
            config.emoji_id,
        ):
            raise ValueError("Starboard and clownboard cannot use the same emoji")
        self.boards[(config.guild_id, config.board_type)] = config
        return config

    def get_board(self, guild_id: int, board_type: str) -> BoardConfig | None:
        return self.boards.get((int(guild_id), board_type.casefold()))

    def update_board(
        self, guild_id: int, board_type: str, **changes: Any
    ) -> BoardConfig:
        """Replace selected cached fields after a successful database update."""
        current = self.get_board(guild_id, board_type)
        if current is None:
            raise KeyError(f"Board is not configured: {guild_id}/{board_type}")
        updated = replace(current, **changes)
        return self.set_board(
            updated.guild_id,
            updated.board_type,
            updated.channel_id,
            enabled=updated.enabled,
            threshold=updated.threshold,
            allow_nsfw=updated.allow_nsfw,
            emoji_name=updated.emoji_name,
            emoji_id=updated.emoji_id,
            emoji_animated=updated.emoji_animated,
            emoji_set_by=updated.emoji_set_by,
        )

    def board_emoji_is_available(
        self,
        guild_id: int,
        board_type: str,
        emoji_name: str,
        emoji_id: int | None = None,
    ) -> bool:
        """Return whether the other board is not already using an emoji."""
        board_type = board_type.casefold()
        emoji_key: tuple[str, int | str] = (
            ("custom", int(emoji_id))
            if emoji_id is not None
            else ("unicode", emoji_name)
        )
        return all(
            other_guild_id != int(guild_id)
            or other_type == board_type
            or other.emoji_key != emoji_key
            for (other_guild_id, other_type), other in self.boards.items()
        )

    def board_default_emoji_is_available(self, guild_id: int, board_type: str) -> bool:
        """Check whether a deleted custom emoji may safely use its fallback."""
        board_type = board_type.casefold()
        if board_type not in BOARD_TYPES:
            raise ValueError(f"Unknown board type: {board_type}")
        return self.board_emoji_is_available(
            guild_id, board_type, DEFAULT_BOARD_EMOJIS[board_type]
        )

    def remove_board(self, guild_id: int, board_type: str) -> BoardConfig | None:
        board_type = board_type.casefold()
        removed = self.boards.pop((int(guild_id), board_type), None)
        for target_type in BOARD_BLOCK_TARGET_TYPES:
            self.board_blocks.pop((int(guild_id), board_type, target_type), None)
        return removed

    def add_board_block(
        self,
        guild_id: int,
        board_type: str,
        target_type: str,
        target_id: int,
    ) -> None:
        board_type = board_type.casefold()
        target_type = target_type.casefold()
        if board_type not in BOARD_TYPES:
            raise ValueError(f"Unknown board type: {board_type}")
        if target_type not in BOARD_BLOCK_TARGET_TYPES:
            raise ValueError(f"Unknown board block target type: {target_type}")
        self.board_blocks.setdefault(
            (int(guild_id), board_type, target_type), set()
        ).add(int(target_id))

    def remove_board_block(
        self,
        guild_id: int,
        board_type: str,
        target_type: str,
        target_id: int,
    ) -> None:
        key = (int(guild_id), board_type.casefold(), target_type.casefold())
        targets = self.board_blocks.get(key)
        if targets is None:
            return
        targets.discard(int(target_id))
        if not targets:
            self.board_blocks.pop(key, None)

    def add_opt_out(self, object_id: int, value: str):
        try:
            if value not in self.opted_out[object_id]:
                self.opted_out[object_id].append(value)
        except KeyError:
            self.opted_out.update({object_id: [value]})

        return self.opted_out[object_id]

    def add_adl(self, channel_id: int):
        self.auto_downloads.add(channel_id)

    def remove_adl(self, channel_id: int):
        self.auto_downloads.discard(channel_id)

    def add_auto_upload(
        self,
        channel_id: int,
        media_types: set[str] | None = None,
    ) -> None:
        """Cache an auto-upload destination and its enabled media types."""
        self.auto_uploads.add(channel_id)
        self.auto_upload_media[channel_id] = set(
            {"images", "gifs", "videos"} if media_types is None else media_types
        )

    def remove_auto_upload(self, channel_id: int) -> None:
        self.auto_uploads.discard(channel_id)
        self.auto_upload_media.pop(channel_id, None)

    def set_hourly_posts(
        self,
        guild_id: int,
        channel_id: int | None,
        media_types: set[str] | None = None,
        interval_minutes: int = 60,
        next_post_at: datetime | None = None,
    ) -> None:
        if channel_id is None:
            self.hourly_posts.pop(guild_id, None)
            self.hourly_post_media.pop(guild_id, None)
            self.hourly_post_intervals.pop(guild_id, None)
            self.hourly_post_next_at.pop(guild_id, None)
            return
        self.hourly_posts[guild_id] = channel_id
        self.hourly_post_media[guild_id] = set(
            {"images", "gifs", "videos"} if media_types is None else media_types
        )
        interval = max(10, int(interval_minutes))
        self.hourly_post_intervals[guild_id] = interval
        if next_post_at is None:
            next_post_at = datetime.now(timezone.utc)
        elif next_post_at.tzinfo is None:
            next_post_at = next_post_at.replace(tzinfo=timezone.utc)
        self.hourly_post_next_at[guild_id] = next_post_at

    def set_hourly_post_next_at(self, guild_id: int, next_post_at: datetime) -> None:
        if guild_id not in self.hourly_posts:
            return
        if next_post_at.tzinfo is None:
            next_post_at = next_post_at.replace(tzinfo=timezone.utc)
        self.hourly_post_next_at[guild_id] = next_post_at

    def add_hourly_post_block(self, guild_id: int, user_id: int) -> None:
        self.hourly_post_blocks.setdefault(guild_id, set()).add(user_id)

    def add_poketwo(self, guild_id: int):
        self.poketwo_guilds.add(guild_id)

    def remove_poketwo(self, guild_id: int):
        self.poketwo_guilds.discard(guild_id)

    def set_poketwo_channel(self, guild_id: int, channel_id: int | None) -> None:
        if channel_id is None:
            self.poketwo_channels.pop(guild_id, None)
        else:
            self.poketwo_channels[guild_id] = channel_id

    def add_reaction_guilds(self, guild_id: int):
        self.auto_reaction_guilds.add(guild_id)

    def remove_reaction_guilds(self, guild_id: int):
        self.auto_reaction_guilds.discard(guild_id)

    def set_auto_reaction_channels(
        self, guild_id: int, channel_ids: Iterable[int] | None
    ) -> None:
        """An empty selection applies the enabled rule server-wide."""
        targets = set() if channel_ids is None else set(map(int, channel_ids))
        if targets:
            self.auto_reaction_targets[guild_id] = targets
        else:
            self.auto_reaction_targets.pop(guild_id, None)

    def add_auto_reaction_channel(self, guild_id: int, channel_id: int) -> None:
        self.auto_reaction_targets.setdefault(guild_id, set()).add(int(channel_id))

    def auto_reaction_channel_allowed(self, guild_id: int, channel_id: int) -> bool:
        """Return whether a channel is eligible for an enabled guild rule."""
        targets = self.auto_reaction_targets.get(guild_id)
        return targets is None or channel_id in targets

    def set_auto_reaction_channel(self, guild_id: int, channel_id: int | None) -> None:
        # Compatibility wrapper for the pre-multi-channel setting.  A null
        # value means server-wide when the feature itself remains enabled.
        self.set_auto_reaction_channels(
            guild_id, None if channel_id is None else {channel_id}
        )

    def get_opted_out(self, object_id: int) -> list[str]:
        try:
            return self.opted_out[object_id]
        except KeyError:
            return []

    def user_tracking_opted_out(self, user_id: int, item: str) -> bool:
        return user_id in self.tracking_disabled_users or item in self.get_opted_out(
            user_id
        )

    def user_history_is_public(self, user_id: int, item: str | None = None) -> bool:
        if user_id in self.tracking_disabled_users:
            return False
        public = user_id not in self.private_history_users
        if item is None:
            return public
        if item not in HISTORY_CATEGORIES or item in self.get_opted_out(user_id):
            return False
        return self.history_visibility.get(user_id, {}).get(item, public)

    def history_visible_to(
        self, owner_id: int, viewer_id: int, item: str | None = None
    ) -> bool:
        return owner_id == viewer_id or self.user_history_is_public(owner_id, item)

    def set_history_public(
        self, user_id: int, public: bool, overrides: dict[str, bool] | None = None
    ) -> None:
        if public:
            self.private_history_users.discard(user_id)
        else:
            self.private_history_users.add(user_id)
        if overrides:
            self.history_visibility[user_id] = dict(overrides)
        else:
            self.history_visibility.pop(user_id, None)

    def user_game_tracking_enabled(self, user_id: int) -> bool:
        """Return whether game results may be saved for a user."""
        return (
            user_id not in self.tracking_disabled_users
            and user_id not in self.game_tracking_disabled_users
        )

    def set_tracking_enabled(self, user_id: int, enabled: bool) -> None:
        if enabled:
            self.tracking_disabled_users.discard(user_id)
        else:
            self.tracking_disabled_users.add(user_id)

    def set_game_tracking_enabled(self, user_id: int, enabled: bool) -> None:
        if enabled:
            self.game_tracking_disabled_users.discard(user_id)
        else:
            self.game_tracking_disabled_users.add(user_id)

    def user_currency_tracking_enabled(self, user_id: int) -> bool:
        """Return whether a user may use currency features."""

        return (
            user_id not in self.tracking_disabled_users
            and user_id not in self.currency_tracking_disabled_users
        )

    def set_currency_tracking_enabled(self, user_id: int, enabled: bool) -> None:
        if enabled:
            self.currency_tracking_disabled_users.discard(user_id)
        else:
            self.currency_tracking_disabled_users.add(user_id)

    def user_game_history_is_public(self, user_id: int) -> bool:
        return (
            user_id not in self.private_game_history_users
            and self.user_game_tracking_enabled(user_id)
        )

    def game_history_visible_to(self, owner_id: int, viewer_id: int) -> bool:
        return owner_id == viewer_id or self.user_game_history_is_public(owner_id)

    def set_game_history_public(self, user_id: int, public: bool) -> None:
        """Cache an explicit game-history visibility choice."""
        if public:
            self.private_game_history_users.discard(user_id)
        else:
            self.private_game_history_users.add(user_id)

    def guild_tracking_enabled(
        self, guild_id: int | None, item: str | None = None
    ) -> bool:
        """Check both server-wide and category switches. DMs have no guild policy."""
        if guild_id is None:
            return True
        if guild_id in self.guild_tracking_disabled:
            return False
        if item is None:
            return True
        disabled = self.get_opted_out(guild_id)
        return not disabled or all(guild_category(key) != item for key in disabled)

    def set_guild_tracking_enabled(self, guild_id: int, enabled: bool) -> None:
        """Cache whether server-owned history collection is enabled."""
        if enabled:
            self.guild_tracking_disabled.discard(guild_id)
        else:
            self.guild_tracking_disabled.add(guild_id)

    def guild_history_is_public(self, guild_id: int) -> bool:
        # Match the schema default, including guilds without a settings row.
        return guild_id not in self.private_guild_history

    def guild_history_visible_to(self, guild: Any, viewer_id: int) -> bool:
        if self.guild_history_is_public(guild.id):
            return True
        member = guild.get_member(viewer_id)
        return member is not None and member.guild_permissions.manage_guild

    def set_guild_history_public(self, guild_id: int, public: bool) -> None:
        """Cache an explicit guild-history visibility choice."""
        if public:
            self.private_guild_history.discard(guild_id)
        else:
            self.private_guild_history.add(guild_id)

    def enable_reaction_tracking(self, user_id: int) -> None:
        self.reaction_tracking_users.add(user_id)

    def disable_reaction_tracking(self, user_id: int) -> None:
        self.reaction_tracking_users.discard(user_id)

    def reaction_tracking_enabled(self, user_id: int) -> bool:
        return (
            user_id in self.reaction_tracking_users
            and user_id not in self.tracking_disabled_users
        )

    @staticmethod
    def _reputation_periods(now: datetime | None = None) -> tuple[date, date]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        day = current.date()
        week = day - timedelta(days=(current.weekday() + 1) % 7)
        return day, week

    def reset_reputation_bonus_cache(self, now: datetime | None = None) -> None:
        """Clear bonus givers and set the active UTC day/week buckets."""

        day, week = self._reputation_periods(now)
        self.reputation_user_bonus_givers.clear()
        self.reputation_guild_bonus_givers.clear()
        self._reputation_user_period = day
        self._reputation_guild_period = week

    def _prepare_reputation_bonus_cache(self, now: datetime | None = None) -> None:
        """Expire cached bonus entries when the UTC day or week changes."""

        day, week = self._reputation_periods(now)
        if self._reputation_user_period != day:
            self.reputation_user_bonus_givers.clear()
            self._reputation_user_period = day
        if self._reputation_guild_period != week:
            self.reputation_guild_bonus_givers.clear()
            self._reputation_guild_period = week

    def add_reputation_user_bonus(
        self,
        giver_id: int,
        source: str = "fishie",
        now: datetime | None = None,
    ) -> None:
        self._prepare_reputation_bonus_cache(now)
        self.reputation_user_bonus_givers.setdefault(giver_id, set()).add(source)

    def add_reputation_guild_bonus(
        self,
        giver_id: int,
        source: str = "fishie",
        now: datetime | None = None,
    ) -> None:
        self._prepare_reputation_bonus_cache(now)
        self.reputation_guild_bonus_givers.setdefault(giver_id, set()).add(source)

    def reputation_bonus_count(self, giver_id: int, now: datetime | None = None) -> int:
        """Return the currently active user and guild reputation bonus count."""

        self._prepare_reputation_bonus_cache(now)
        return len(self.reputation_user_bonus_givers.get(giver_id, ())) + len(
            self.reputation_guild_bonus_givers.get(giver_id, ())
        )

    async def _load_reputation(self, pool: asyncpg.Pool) -> None:
        # Reputation XP bonuses are shared by Fishie and imported Tatsu
        # events.  Load only the active UTC day/week once at startup, then
        # reputation.py updates these sets as new events arrive.
        now = datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - timedelta(days=(day_start.weekday() + 1) % 7)
        self.reset_reputation_bonus_cache(now)
        reputation_events = await pool.fetch(
            """
            SELECT giver_id, kind, source
            FROM reputation_events
            WHERE (
                kind = 'user'
                AND receiver_id = $1
                AND created_at >= $2
                AND created_at < $5
            ) OR (
                kind = 'guild'
                AND guild_id = $3
                AND created_at >= $4
                AND created_at < $5
            )
            """,
            REPUTATION_BONUS_USER_ID,
            day_start,
            REPUTATION_BONUS_GUILD_ID,
            week_start,
            now,
        )
        for row in reputation_events:
            if row["kind"] == "user":
                self.add_reputation_user_bonus(row["giver_id"], row["source"], now)
            else:
                self.add_reputation_guild_bonus(row["giver_id"], row["source"], now)

    async def _load_commands(self, pool: asyncpg.Pool) -> None:
        for row in await pool.fetch("SELECT guild_id, prefix FROM guild_prefixes"):
            self.add_prefix(row["guild_id"], row["prefix"])

        disabled_commands = await pool.fetch(
            "SELECT guild_id, command, channel_id FROM command_disables"
        )
        for row in disabled_commands:
            self.add_disabled_command(
                row["guild_id"], row["command"], row["channel_id"]
            )

        global_command_disables = await pool.fetch(
            "SELECT target, target_type FROM global_command_disables"
        )
        for row in global_command_disables:
            target = str(row["target"]).casefold()
            if row["target_type"] == "cog":
                self.globally_disabled_cogs.add(target)
            else:
                self.globally_disabled_commands.add(target)

        global_user_blocks = await pool.fetch("SELECT user_id FROM global_user_blocks")
        self.globally_blocked_users.update(
            int(row["user_id"]) for row in global_user_blocks
        )

    async def _load_privacy(self, pool: asyncpg.Pool) -> None:
        for row in await pool.fetch("SELECT user_id, items FROM opted_out"):
            for item in row["items"]:
                self.add_opt_out(row["user_id"], item)
        for row in await pool.fetch("SELECT guild_id, items FROM guild_opted_out"):
            for item in row["items"]:
                self.add_opt_out(row["guild_id"], item)

        user_privacy_settings = await pool.fetch("""
            SELECT
                user_id,
                tracking_enabled,
                history_public,
                game_tracking_enabled,
                game_history_public,
                currency_tracking_enabled,
                history_visibility
            FROM user_settings
            """)
        for row in user_privacy_settings:
            user_id = row["user_id"]
            if not row["tracking_enabled"]:
                self.tracking_disabled_users.add(user_id)
            self.set_history_public(
                user_id, row["history_public"], row["history_visibility"]
            )
            if not row["game_tracking_enabled"]:
                self.game_tracking_disabled_users.add(user_id)
            if not row.get("currency_tracking_enabled", True):
                self.currency_tracking_disabled_users.add(user_id)
            self.set_game_history_public(user_id, bool(row["game_history_public"]))

    async def _load_opt_ins(self, pool: asyncpg.Pool) -> None:
        reaction_tracking = await pool.fetch(
            "SELECT user_id FROM reaction_tracking WHERE enabled = TRUE"
        )
        for row in reaction_tracking:
            self.enable_reaction_tracking(row["user_id"])

        for row in await pool.fetch(
            "SELECT user_id, include_history FROM message_tracking WHERE enabled"
        ):
            self.message_tracking_users[row["user_id"]] = row["include_history"]

    async def _load_guilds(self, pool: asyncpg.Pool) -> None:
        guild_settings = await pool.fetch("SELECT * FROM guild_settings")
        for row in guild_settings:
            guild_id = row["guild_id"]
            adl = row["auto_download"]
            auto_upload = row.get("auto_upload")
            auto_upload_types = {
                key
                for key, enabled in (
                    ("images", row.get("auto_upload_images", True)),
                    ("gifs", row.get("auto_upload_gifs", True)),
                    ("videos", row.get("auto_upload_videos", True)),
                )
                if enabled
            }
            poketwo = row["poketwo"]
            poketwo_channel = row.get("poketwo_channel")
            auto_reactions = row["auto_reactions"]
            auto_reactions_channel = row.get("auto_reactions_channel")
            pinboard = row["pinboard"]
            if not row["tracking_enabled"]:
                self.guild_tracking_disabled.add(guild_id)
            self.set_guild_history_public(guild_id, bool(row["history_public"]))

            if adl:
                self.add_adl(adl)

            if auto_upload:
                self.add_auto_upload(auto_upload, auto_upload_types)

            if pinboard:
                self.add_pinboard(guild_id, pinboard)

            if poketwo:
                self.add_poketwo(guild_id)
                self.set_poketwo_channel(guild_id, poketwo_channel)

            if auto_reactions:
                self.add_reaction_guilds(guild_id)
                # A missing target row means the rule applies server-wide.
                # The legacy column is still loaded for databases that have
                # not yet run the multi-channel migration.
                self.set_auto_reaction_channel(guild_id, auto_reactions_channel)

        # Multi-channel reaction targets are kept separately from the legacy
        # guild_settings column.  Loading them after the legacy values lets
        # the new table take precedence while preserving old installations.
        try:
            reaction_targets = await pool.fetch(
                "SELECT guild_id, channel_id FROM guild_auto_reaction_channels"
            )
        except asyncpg.UndefinedTableError:
            # Older databases may not have the optional table until the next
            # migration.  Keep the legacy cache in that case.
            reaction_targets = []
        for target in reaction_targets:
            self.add_auto_reaction_channel(target["guild_id"], target["channel_id"])

    async def _load_hourly_posts(self, pool: asyncpg.Pool) -> None:
        # Hourly-post settings live in their own table, so load them
        # independently of ``guild_settings``.  A guild that only enables
        # hourly posts must not need an unrelated server setting row to have
        # its scheduler restored after a restart.
        hourly_posts = await pool.fetch(
            "SELECT guild_id, channel_id, images, gifs, videos, interval_minutes, "
            "next_post_at FROM guild_hourly_posts"
        )
        for hourly in hourly_posts:
            guild_id = hourly["guild_id"]
            hourly_types = {
                key
                for key, enabled in (
                    ("images", hourly["images"]),
                    ("gifs", hourly["gifs"]),
                    ("videos", hourly["videos"]),
                )
                if enabled
            }
            self.set_hourly_posts(
                guild_id,
                hourly["channel_id"],
                hourly_types,
                int(hourly.get("interval_minutes") or 60),
                hourly.get("next_post_at"),
            )

        hourly_blocks = await pool.fetch(
            "SELECT guild_id, user_id FROM guild_hourly_post_blocks"
        )
        for blocked in hourly_blocks:
            self.add_hourly_post_block(blocked["guild_id"], blocked["user_id"])

    async def _load_boards(self, pool: asyncpg.Pool) -> None:
        board_rows = await pool.fetch(
            "SELECT guild_id, board_type, channel_id, enabled, threshold, "
            "allow_nsfw, emoji_name, emoji_id, emoji_animated, emoji_set_by "
            "FROM guild_boards"
        )
        for board in board_rows:
            self.set_board(
                board["guild_id"],
                board["board_type"],
                board["channel_id"],
                enabled=board["enabled"],
                threshold=board["threshold"],
                allow_nsfw=board["allow_nsfw"],
                emoji_name=board["emoji_name"],
                emoji_id=board["emoji_id"],
                emoji_animated=board["emoji_animated"],
                emoji_set_by=board["emoji_set_by"],
            )

        board_blocks = await pool.fetch(
            "SELECT guild_id, board_type, target_type, target_id "
            "FROM guild_board_blocks"
        )
        for blocked in board_blocks:
            self.add_board_block(
                blocked["guild_id"],
                blocked["board_type"],
                blocked["target_type"],
                blocked["target_id"],
            )

    async def _load_accounts(self, pool: asyncpg.Pool, logger: Logger) -> None:
        accounts = await pool.fetch("SELECT user_id, lastfm, anilist FROM accounts")
        for row in accounts:
            self.update_accounts(
                row["user_id"], last_fm=row["lastfm"], anilist=row["anilist"]
            )

        user_badges = await pool.fetch("""
            SELECT user_id, emoji_name, emoji_id, is_custom, animated,
                   badge_key, text, created_at
            FROM user_badges
            WHERE active
            ORDER BY id
            """)
        for row in user_badges:
            user_id = int(row["user_id"])
            self.user_badges.setdefault(user_id, []).append(
                {
                    "emoji_name": row["emoji_name"],
                    "emoji_id": row["emoji_id"],
                    "is_custom": bool(row["is_custom"]),
                    "animated": bool(row["animated"]),
                    "text": row["text"],
                    "badge_key": row["badge_key"],
                    "created_at": row["created_at"],
                }
            )

        user_colors = await pool.fetch("""
            SELECT user_id, color_key, hex_value
            FROM user_colors
            WHERE active AND equipped
            """)
        for row in user_colors:
            try:
                self.set_user_color(
                    int(row["user_id"]),
                    str(row["color_key"]),
                    str(row["hex_value"]),
                )
            except (TypeError, ValueError):
                logger.warning(
                    "Ignoring invalid equipped user color for user %s",
                    row.get("user_id") if hasattr(row, "get") else "unknown",
                )


async def populate_cache(bot: Fishie) -> None:
    """Stage database-backed values without clearing live preferences mid-refresh."""
    pool = bot.pool
    cache = db_cache()
    await cache._load_reputation(pool)
    await cache._load_commands(pool)
    await cache._load_privacy(pool)
    await cache._load_opt_ins(pool)
    await cache._load_guilds(pool)
    await cache._load_hourly_posts(pool)
    await cache._load_boards(pool)
    await cache._load_accounts(pool, bot.logger)

    cached_roblox_templates = {}
    cached_honeypots: dict[int, set[int]] = {}
    roblox_templates = await pool.fetch(
        "SELECT asset_id, image_url, extra FROM roblox_templates"
    )
    for row in roblox_templates:
        extra = (
            json.loads(row["extra"])
            if isinstance(row["extra"], str)
            else (row["extra"] or {})
        )
        cached_roblox_templates[row["asset_id"]] = (
            row["image_url"],
            extra,
            datetime.now(timezone.utc),
        )

    consent_rows = await pool.fetch(
        "SELECT user_id FROM mudae_dm_consent WHERE consented = TRUE"
    )
    cached_mudae_consent = {row["user_id"] for row in consent_rows}

    honeypot_rows = await pool.fetch(
        "SELECT guild_id, channel_id FROM honeypot_channels"
    )
    for row in honeypot_rows:
        cached_honeypots.setdefault(row["guild_id"], set()).add(row["channel_id"])

    banned_rows = await pool.fetch("SELECT ip FROM banned_ips")
    cached_banned_ips = {row["ip"] for row in banned_rows}

    # Keep the cache object's identity. Publish only after every read succeeds.
    vars(bot.db_cache).update(vars(cache))
    bot.cached_roblox_templates = cached_roblox_templates
    bot.cached_mudae_consent = cached_mudae_consent
    bot.cached_honeypots = cached_honeypots
    bot.cached_banned_ips = cached_banned_ips
    bot.logger.info(
        "Cache loaded: %d guild prefixes, %d disabled commands, %d boards, "
        "%d Last.fm accounts, %d AniList accounts, %d honeypots",
        sum(map(len, cache.prefixes.values())),
        len(cache.disabled_commands),
        len(cache.boards),
        len(cache.lastfm),
        len(cache.anilist),
        len(honeypot_rows),
    )
