from __future__ import annotations

import asyncio
import copy
import datetime
import json
import os
import pkgutil
import random
import re
import sys
import traceback
from io import StringIO
from logging import Logger
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
    cast,
)

import aiohttp
import asyncpg
import discord
from cachetools import TTLCache
from discord import app_commands
from discord.abc import Messageable
from discord.ext import commands

from utils import (
    MESSAGE_RE,
    Config,
    DownloadPool,
    EmojiInputType,
    Emojis,
    TrackingConsentRequired,
    update_pokemon,
)
from utils.credentials import encrypt_logger_credentials

from .badges import BadgeService, reconcile_stat_badges
from .cache import (
    REPUTATION_BONUS_GUILD_ID,
    REPUTATION_BONUS_USER_ID,
    db_cache,
)
from .currency import CurrencyService
from .database import check_database
from .handoff import is_legacy_instance
from .lastfm import LastFmReads
from .operations import Draining, Operations
from .reloading import ReloadManager
from .service_state import ServiceState

BotInstance = Literal["legacy", "new", "testing"]

# Application IDs are not secrets.  They are only fallbacks for the short
# period before Discord has populated ``Client.user`` (or when a partial
# config is used by a management script).  Deployments can override these in
# the ``[ids]`` section of config.toml.
LEGACY_BOT_ID = 876391494485950504
NEW_BOT_ID = 1537535633038381190


def normalize_bot_instance(
    value: str | None = None,
    *,
    testing: bool = False,
) -> BotInstance:
    """Return the configured Fishie application role."""

    requested = value if value is not None else os.getenv("FISHIE_BOT_INSTANCE")
    if requested is None or not requested.strip():
        requested = "testing" if testing else "new"
    normalized = requested.strip().casefold()
    aliases = {
        "old": "legacy",
        "main": "new",
        "primary": "new",
        "prod": "new",
        "production": "new",
        "replacement": "new",
        "newbot": "new",
        "test": "testing",
    }
    normalized = aliases.get(normalized, normalized)
    if normalized not in {"legacy", "new", "testing"}:
        raise ValueError("FISHIE_BOT_INSTANCE must be one of: legacy, new, testing")
    if testing and normalized != "testing":
        raise ValueError(
            "The --testing flag cannot be combined with a non-testing instance"
        )
    return cast(BotInstance, normalized)


SILENT_COMMAND_USERS: dict[str, frozenset[int]] = {
    "crab": frozenset({662378595192274974}),
}

# Leave room for the code-block wrapper and the report header. Discord applies
# a 4,000-character displayable-text limit to the Components V2 payload.
# The inline report also contains the source, author, invocation, and headings.
# Keep these values comfortably below Components V2's 4,000-character aggregate
# displayable-text limit. Longer diagnostics are sent in ``large.txt``.
ERROR_COMPONENT_CHUNK = 2_200
ERROR_INVOCATION_LIMIT = 700
_ERROR_URL_QUERY_RE = re.compile(r"(?i)(https?://[^\s<>\"']+)\?[^\s<>\"']*")
_ERROR_WEBHOOK_RE = re.compile(
    r"(?i)(https?://(?:[\w-]+\.)?discord(?:app)?\.com/api/"
    r"(?:v\d+/)?webhooks/\d+/)[^\s/<>\"'?#]+"
)
_ERROR_AUTH_RE = re.compile(
    r"(?i)(\b(?:authorization|x-api-key|api[_-]?key|(?:access[_-]?|refresh[_-]?)?token|"
    r"(?:client[_-]?)?secret|password)[\"']?\s*[:=,]\s*)"
    r"(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|"
    r"(?:bearer\s+|bot\s+|basic\s+)?[^\s,;<>\"'}\)]+)"
)


def _error_chunks(value: str, limit: int = ERROR_COMPONENT_CHUNK) -> list[str]:
    """Split error text into safe Components V2-sized chunks."""
    value = value or "No error text was provided."
    value = value.replace("```", "`\u200b``")
    return [value[index : index + limit] for index in range(0, len(value), limit)]


def _error_code_block(value: str) -> str:
    return f"```text\n{value.replace('```', '`\u200b``')}\n```"


def _redact_error_text(value: object, redact: Callable[[str], str]) -> str:
    """Remove configured secrets and common bearer data from diagnostics."""
    text = redact(str(value))
    text = _ERROR_WEBHOOK_RE.sub(r"\1[REDACTED]", text)
    text = _ERROR_URL_QUERY_RE.sub(r"\1?[REDACTED]", text)
    return _ERROR_AUTH_RE.sub(r"\1[REDACTED]", text)


def _error_inline(value: object, redact: Callable[[str], str]) -> str:
    text = _redact_error_text(value, redact)
    text = discord.utils.escape_markdown(text)
    text = discord.utils.escape_mentions(text)
    return text


def _error_user_name(user: object | None) -> str | None:
    if user is None:
        return None
    return str(
        getattr(user, "display_name", None)
        or getattr(user, "global_name", None)
        or getattr(user, "name", None)
        or user
    )


def _interaction_invocation(
    interaction: discord.Interaction | None,
    command_name: str | None = None,
) -> str | None:
    if interaction is None:
        return None
    data = interaction.data
    if not isinstance(data, dict):
        return f"/{command_name}" if command_name else None

    def render_options(options: object) -> str:
        if not isinstance(options, list):
            return ""
        parts: list[str] = []
        for option in options:
            if not isinstance(option, dict) or not option.get("name"):
                continue
            name = str(option["name"])
            nested = render_options(option.get("options"))
            if nested:
                parts.append(f"{name} {nested}")
            elif "value" in option:
                parts.append(f"{name}=[REDACTED]")
            else:
                parts.append(name)
        return " ".join(parts)

    name = command_name or str(data.get("name") or "unknown")
    options = render_options(data.get("options"))
    invocation = f"/{name}" + (f" {options}" if options else "")
    custom_id = data.get("custom_id")
    if custom_id:
        invocation += " [component]"
    return invocation


if TYPE_CHECKING:
    from extensions.context import Context
    from extensions.discord_ext import Discord as DiscordCog
    from extensions.events import Events
    from extensions.lastfm import Lastfm
    from extensions.logging import Logging
    from extensions.moderation import Moderation
    from extensions.mudae import Mudae
    from extensions.settings import Settings
    from extensions.tools import Tools

    # from extensions.fishing import Fishing
    from .cog import Cog

FCT = TypeVar("FCT", bound="Context")

APP_PARAMETER_DESCRIPTIONS = {
    "amount": "Amount to use for this command",
    "channel": "Discord channel to use",
    "channel_name": "Channel name to use",
    "command": "Command to use",
    "command_name": "Command name to look up",
    "disabled": "Whether this setting should be disabled",
    "event": "Event type to configure",
    "guild": "Discord server to use",
    "guild_id": "Discord server ID to look up",
    "hidden": "Whether hidden entries should be included",
    "id": "Record ID to use",
    "limit": "Maximum number of results",
    "member": "Server member to view",
    "query": "Search query",
    "server": "Discord server to use",
    "size": "Grid size such as 3x3",
    "time_period": "Time period to display",
    "user": "Discord user to view",
    "username": "Account username or profile URL",
}

ROTATING_STATUSES: tuple[str, ...] = (
    "fish help",
    "fish anime mob psycho",
    "fish anime re:zero",
    "fish manga mob psycho",
    "fish image dr pepper",
    "fish character emilia",
    "fish remind 67 minutes",
    "fish download",
    "fish video",
    "fish post",
    "fish fm",
    "fish anilist",
    "fish caption @fishie i love dr pepper",
    "fish click",
    "fish movie the lego movie",
    "fish show cowboy bebop",
    "fish twitch follow @pge4",
    "fish highlight",
    "fish cube @fishie",
    "fish globe @fishie",
    "fish chart",
    "fish phone",
    "fish badapple",
    "fish play aint no rest for the wicked",
    "can you hear me?",
    "i love you",
    "the cake is a lie",
    "fish game portal 2",
    "{commands_ran:,} commands ran",
    "{commands_ran_today:,} commands ran today",
    "Most used command today: {command_name}",
    "did you know rawr means i love you in dinosaur",
    "i love dr pepper",
    "woof",
    "22",
    "fish game balatro",
    "fish blackjack",
    "fish show better call saul"
)
STATUS_ROTATION_INTERVAL = 60 * 30


def describe_missing_app_parameters(command: Any) -> None:
    """Give every app-command option a useful Discord description."""
    if isinstance(command, app_commands.Group):
        for child in command.commands:
            describe_missing_app_parameters(child)
        return
    if not isinstance(command, app_commands.Command):
        return
    descriptions: dict[str, str] = {}
    for parameter in command.parameters:
        if parameter.description and parameter.description not in {
            "…",
            "No description provided",
        }:
            continue
        descriptions[parameter.name] = APP_PARAMETER_DESCRIPTIONS.get(
            parameter.name,
            f"{parameter.name.replace('_', ' ').capitalize()} for this command",
        )
    for name, description in descriptions.items():
        internal_parameter = command._params.get(name)
        if internal_parameter is not None:
            internal_parameter.description = app_commands.locale_str(description)


# These commands read saved, non-game history that is private until the user
# acknowledges the tracking notice. Live lookups and public statistics such
# as activity, command/download/emoji stats, and corn are deliberately not
# included. Snipe and editsnipe have their own moderation/privacy controls.
TRACKING_CONSENT_COMMANDS = frozenset(
    {
        "avatars",
        "avatarhistory",
        "discrims",
        "icons",
        "joins",
        "names",
        "nicknames",
        "servertags",
        "servernames",
        "status",
        "statuscalendar",
        "statuscal",
        "statushistory",
        "statuses",
        "usernames",
        "uptime",
        "user",
    }
)

# ``stats`` is also the parent for a few history leaderboards. Keep those
# explicitly scoped rather than requiring consent for the public command and
# download/emoji statistics that use the same parent group.
TRACKING_CONSENT_EXACT_COMMANDS = frozenset(
    {
        "stats joins",
        "stats join",
        "stats voice",
        "stats calls",
        "stats music",
        "tag stats",
    }
)

TRACKING_CONSENT_EXCLUDED_COMMANDS = (
    "stats click",
    "stats clicks",
    "stats clickstats",
    "stats tictactoe",
    "stats ttt",
    "stats connectfour",
    "stats connect4",
    "stats connect-four",
    "stats c4",
    "stats higher-or-lower",
    "stats hol",
    "stats higherorlower",
    "stats highorlow",
    "stats higherlower",
    "stats highlow",
    "stats heads-or-tails",
    "stats headsortails",
    "stats headortail",
    "stats coinflip",
    "stats cf",
    "stats reactions",
    "stats wordbomb",
    "stats wb",
    "stats word-bomb",
    "stats lastletter",
    "stats lastl",
    "stats last-letter",
    "stats lightsout",
    "stats lights-out",
    "stats lights",
    # Reaction history has its own opt-in switch for the person giving a
    # reaction.  Do not conflate that with the general saved-history consent.
    "reactions",
)

TRACKING_CONSENT_EXACT_EXCLUSIONS = frozenset(
    {
        "user",
        "user info",
        "user avatar",
        "user avatar get",
        "user banner",
    }
)


def command_requires_tracking_consent(
    command: Any | None,
) -> bool:
    """Return whether *command* may expose saved non-game history.

    Extensions can opt in explicitly with ``extras={"tracking_consent":
    True}``.  The qualified-name fallback keeps older commands covered and
    means aliases resolve to the canonical command name before this check.
    """

    if command is None:
        return False
    current: Any = command
    while current is not None:
        extras = getattr(current, "extras", None)
        if isinstance(extras, dict) and extras.get("tracking_consent") is True:
            return True
        current = getattr(current, "parent", None)

    qualified = str(getattr(command, "qualified_name", "")).casefold()
    if qualified == "commandstats" or qualified.startswith("commandstats "):
        qualified = "stats" + qualified[len("commandstats") :]
    # ``user`` is the fallback for the current user-info lookup. Its history
    # subcommands are covered by the root below, but the fallback and current
    # avatar/banner views are not tracking-history commands.
    if qualified in TRACKING_CONSENT_EXACT_EXCLUSIONS:
        return False
    if any(
        qualified == excluded or qualified.startswith(f"{excluded} ")
        for excluded in TRACKING_CONSENT_EXCLUDED_COMMANDS
    ):
        return False
    if qualified in TRACKING_CONSENT_EXACT_COMMANDS:
        return True
    if qualified in {"stats", "commandstats"}:
        return False
    root = qualified.split(" ", 1)[0]
    if root not in TRACKING_CONSENT_COMMANDS:
        return False
    return True


class TrackingConsentView(discord.ui.LayoutView):
    """Consent prompt shown before a user opens saved activity history."""

    def __init__(
        self,
        ctx: commands.Context[Any] | None = None,
        *,
        bot: Fishie | None = None,
        user_id: int | None = None,
    ) -> None:
        super().__init__(timeout=180)
        if ctx is None and (bot is None or user_id is None):
            raise TypeError("ctx or both bot and user_id are required")
        self.ctx = ctx
        self.bot = ctx.bot if ctx is not None else bot
        self.user_id = ctx.author.id if ctx is not None else user_id
        self.message: discord.Message | None = None
        self.status = discord.ui.TextDisplay(
            "## Tracking consent\n"
            "Some Fishie commands show saved history such as previous avatars, "
            "usernames, status, and joins. Please confirm that you want this history to "
            "be available to others. Accepting makes your saved history public. "
            "Voice stats also save when and where you join and leave calls to calculate "
            "time with other consenting members. No audio is recorded. "
            "You can make history private or turn tracking off in `fish settings`."
        )
        self.accept = discord.ui.Button(
            label="I agree", style=discord.ButtonStyle.success
        )
        self.decline = discord.ui.Button(
            label="Not now", style=discord.ButtonStyle.secondary
        )
        self.accept.callback = self._accept
        self.decline.callback = self._decline
        self._render()

    def _render(self) -> None:
        self.clear_items()
        self.add_item(
            discord.ui.Container(
                self.status,
                discord.ui.ActionRow(self.accept, self.decline),
                accent_color=self.bot.embedcolor if self.bot is not None else None,
            )
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.user_id:
            return True
        await interaction.response.send_message(
            "This consent prompt belongs to the person who ran the command.",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return False

    async def on_timeout(self) -> None:
        self.accept.disabled = True
        self.decline.disabled = True
        self._render()
        if self.message is not None:
            try:
                await self.message.edit(
                    view=self,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass

    async def _accept(self, interaction: discord.Interaction) -> None:
        assert self.bot is not None and self.user_id is not None
        user_id = self.user_id
        await self.bot.pool.execute(
            """
            INSERT INTO user_settings (user_id, tracking_consent, history_public)
            VALUES ($1, TRUE, TRUE)
            ON CONFLICT (user_id) DO UPDATE
            SET tracking_consent = TRUE,
                history_public = TRUE
            """,
            user_id,
        )
        self.bot.db_cache.set_tracking_consent(user_id)
        self.bot.dispatch("voice_tracking_enabled", user_id, None)
        self.bot.db_cache.set_history_public(user_id, True)
        self.accept.disabled = True
        self.decline.disabled = True
        self.status.content = (
            "## Tracking consent saved\n"
            "Your saved history is now public. You can change this any time in "
            "`fish settings`."
        )
        self._render()
        await interaction.response.edit_message(
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if self.ctx is not None and self.ctx.interaction is None:
            # Continue the text command that opened the prompt after Discord
            # has acknowledged the button interaction.
            await self.bot.invoke(self.ctx)
        else:
            self.status.content = (
                "## Tracking consent saved\n"
                "Your saved history is now public. Run the command again to "
                "view it. You can change this any time in `fish settings`."
            )
            self._render()
            await interaction.edit_original_response(
                view=self,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    async def _decline(self, interaction: discord.Interaction) -> None:
        self.accept.disabled = True
        self.decline.disabled = True
        self.status.content = (
            "## Tracking consent not given\n"
            "The tracking command was not run. You can accept later by using "
            "the command again."
        )
        self._render()
        await interaction.response.edit_message(
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )


def required_intents() -> discord.Intents:
    """Enable only gateway events used by Fishie's loaded extensions."""

    intents = discord.Intents.none()
    intents.guilds = True
    intents.members = True
    intents.moderation = True
    intents.emojis_and_stickers = True
    intents.webhooks = True
    intents.messages = True
    intents.reactions = True
    intents.typing = True
    intents.voice_states = True
    intents.message_content = True
    intents.presences = True
    return intents


async def get_prefix(bot: Fishie, message: discord.Message) -> List[str]:
    prefixes = (
        ["fish"]
        if message.guild is None
        else list(bot.db_cache.prefixes.get(message.guild.id, ()))
    )
    if bot.testing:
        prefixes = [";", *(p for p in prefixes if p != "fish")]
    else:
        prefixes.append("🐟")

    # discord.py compares the returned prefix literally, so preserve the user's casing.
    for prefix in prefixes:
        actual = message.content[: len(prefix)]
        if actual.casefold() == prefix.casefold():
            if message.content.startswith(" ", len(prefix)):
                actual += " "
            return commands.when_mentioned_or(actual)(bot, message)

    return commands.when_mentioned_or(*prefixes)(bot, message)


class FishieCommandTree(app_commands.CommandTree[Any]):
    """Command tree with Fishie's owner-managed global restrictions."""

    _declared_commands: dict[str, Any] | None = None

    def add_command(self, command: Any, /, **kwargs: Any) -> None:
        try:
            super().add_command(command, **kwargs)
        except app_commands.CommandLimitReached as error:
            # During startup and reload this is the ungrouped declaration index.
            # discord.py has checked duplicates; enforce the limit on the public
            # layout instead. Never relax it for live additions or context menus.
            if (
                self._declared_commands is not None
                or error.guild_id is not None
                or not isinstance(command, (app_commands.Command, app_commands.Group))
            ):
                raise
            root = command.root_parent or command
            self._global_commands[root.name] = root

    def organize(self) -> None:
        """Publish the grouped menu once, after all cogs have registered."""
        from .app_layout import build_layout

        if self._declared_commands is None:
            self._declared_commands = self._global_commands
            self._global_commands = build_layout(self._declared_commands)

    async def _call(self, interaction: discord.Interaction[Any]) -> None:
        # Both hybrid and pure app commands bypass Bot.invoke, as do context menus.
        ops: Operations = self.client.operations
        if not ops.accepting:
            name = getattr(interaction.command, "qualified_name", "")
            if name in _DRAIN_CONTROLS:
                await super()._call(interaction)
            elif interaction.type == discord.InteractionType.autocomplete:
                await interaction.response.autocomplete([])
            else:
                await interaction.response.send_message(str(Draining()), ephemeral=True)
            return
        with ops.track("commands"):
            await super()._call(interaction)

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        bot = self.client
        check = getattr(bot, "_check_app_command_disabled", None)
        if check is None:
            return True
        return await check(interaction)

    async def on_error(
        self,
        interaction: discord.Interaction[Any],
        error: app_commands.AppCommandError,
    ) -> None:
        """Use a Discord relative timestamp for application cooldowns."""

        if isinstance(error, app_commands.CommandOnCooldown):
            expires_at = datetime.datetime.now(
                datetime.timezone.utc
            ) + datetime.timedelta(seconds=max(0.0, float(error.retry_after)))
            content = (
                "You are on cooldown. Try again "
                f"{discord.utils.format_dt(expires_at, 'R')}."
            )
            if interaction.response.is_done():
                await interaction.followup.send(
                    content,
                    allowed_mentions=discord.AllowedMentions.none(),
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    content,
                    allowed_mentions=discord.AllowedMentions.none(),
                    ephemeral=True,
                )
            return
        await super().on_error(interaction, error)


_DRAIN_CONTROLS = {
    "hangup", "bid", "stop", "disconnect", "skip", "pause",
    "music stop", "music disconnect", "music skip", "music queue pause", "music jam end",
}


class Fishie(commands.Bot):
    custom_emojis = Emojis()
    cached_covers: Dict[str, Tuple[str, bool]] = {}
    cached_roblox_templates: dict[int, tuple[str, dict, datetime.datetime]] = {}
    cached_mudae_consent: set[int] = set()
    cached_honeypots: dict[int, set[int]] = {}
    cached_banned_ips: set[str] = set()
    _steam_oauth_states: dict[str, dict[str, int | str]]
    _spotify_oauth_states: dict[str, dict[str, int | str]]
    _anilist_oauth_states: dict[str, dict[str, int | str]]
    _lastfm_oauth_states: dict[str, dict[str, int | str]]
    pokemon: List[str]
    error_logs: discord.Webhook | None

    def __init__(
        self,
        config: Config,
        logger: Logger,
        pool: asyncpg.Pool,
        session: aiohttp.ClientSession,
        testing: bool = False,
        instance: str | None = None,
    ):
        self.config: Config = config
        self.instance: BotInstance = normalize_bot_instance(instance, testing=testing)
        # Keep ``testing`` in sync with the selected instance so callers that
        # only provide FISHIE_BOT_INSTANCE=testing still use the testing DB and
        # command prefix.  Existing callers passing testing=True retain their
        # previous behavior through normalize_bot_instance().
        self.testing: bool = self.instance == "testing"
        self.db_cache = db_cache()
        self.currency = CurrencyService(pool)
        self.badges = BadgeService(pool)
        self.logger: Logger = logger
        self.pool = pool
        self.session = session
        self.start_time: datetime.datetime
        self.context_cls: Type[commands.Context[Fishie]] = commands.Context
        extension_root = Path(__file__).resolve().parents[1] / "extensions"
        self._extensions = [
            module.name
            for module in pkgutil.iter_modules(
                [str(extension_root)], prefix="extensions."
            )
        ]
        self.spotify_key: Optional[str] = None
        self.cached_covers: Dict[str, Tuple[str, bool]] = {}
        self.cached_roblox_templates: dict[int, tuple[str, dict, datetime.datetime]] = (
            {}
        )
        self.cached_mudae_consent: set[int] = set()
        self.cached_honeypots: dict[int, set[int]] = {}
        self.cached_banned_ips: set[str] = set()
        self.media_semaphore = asyncio.Semaphore(3)
        self.download_pool = DownloadPool()
        self.operations = Operations()
        self.service_state = ServiceState(self)
        self.reload_manager = ReloadManager(self)
        self.operations.pin = self.reload_manager.pin
        self._control: Any = None
        self._resources_closed = False
        self._oauth_refresh_tasks: set[asyncio.Task[Any]] = set()
        self._eventsub_tasks: set[asyncio.Task[Any]] = set()
        self._status_rotation_task: asyncio.Task[None] | None = None
        self._status_rotation_index = 0
        self._restart_message_checked = False
        self.error_logs = None
        self.messages: TTLCache[str, discord.Message] = TTLCache[str, discord.Message](
            maxsize=1000, ttl=300.0
        )  # {repr(ctx): message(from ctx.send) }
        self.support_invite: str = "https://discord.gg/rM9u4MRFBE"
        self.lastfm_reads = LastFmReads(
            session, self.config["keys"]["lastfm"], self.config["keys"].get("lastfm_fb")
        )

        super().__init__(
            command_prefix=get_prefix,
            intents=required_intents(),
            enable_raw_presences=True,
            strip_after_prefix=True,
            tree_cls=FishieCommandTree,
        )
        self.add_check(self._check_command_disabled)
        self.add_check(self._check_tracking_consent)

    @property
    def is_new_bot(self) -> bool:
        """Whether this process is running the replacement application."""

        return self.instance == "new"

    @property
    def is_legacy_bot(self) -> bool:
        """Whether this process is running the original application."""

        return self.instance == "legacy"

    @property
    def is_testing_bot(self) -> bool:
        """Whether this process is running the testing application."""

        return self.instance == "testing"

    @property
    def configured_bot_id(self) -> int:
        """Return the configured ID before Discord's ready event.

        ``Client.user`` is authoritative once logged in.  The optional IDs in
        config.toml make the value explicit for deployments; known IDs remain
        safe fallbacks for existing configurations that predate dual-bot
        support.
        """

        ids = self.config.get("ids", {})
        if self.is_new_bot:
            configured = ids.get("new_bot_id")
            return int(configured or NEW_BOT_ID)
        if self.is_testing_bot:
            configured = ids.get("testing_bot_id")
            if configured:
                return int(configured)
        configured = ids.get("bot_id")
        return int(configured or LEGACY_BOT_ID)

    @property
    def new_bot_id(self) -> int:
        """Return the replacement application's configured/public ID."""

        ids = self.config.get("ids", {})
        return int(ids.get("new_bot_id") or NEW_BOT_ID)

    @property
    def legacy_bot_id(self) -> int:
        """Return the original application's configured/public ID."""

        ids = self.config.get("ids", {})
        return int(ids.get("bot_id") or LEGACY_BOT_ID)

    @property
    def active_bot_id(self) -> int:
        """Return the logged-in account ID, with a startup-safe fallback."""

        return int(self.user.id) if self.user is not None else self.configured_bot_id

    @property
    def active_application_id(self) -> int:
        """Return the OAuth/application ID for the selected bot instance."""

        # discord.py obtains this value from Discord after login.  The bot
        # account ID and application ID are identical for Fishie, so the
        # configured/ready account ID is a reliable pre-ready fallback.
        try:
            application_id = super().application_id
        except AttributeError:
            # Lightweight management scripts/tests may inspect identity
            # before commands.Bot has initialized its connection state.
            application_id = None
        return int(application_id or self.active_bot_id)

    @property
    def oauth_client_secret(self) -> str:
        """Return the OAuth secret matching this bot application."""

        keys = self.config.get("keys", {})
        if self.is_new_bot:
            secret = keys.get("new_client_secret")
            if secret:
                return str(secret)
        return str(keys.get("client_secret") or "")

    @staticmethod
    def _command_disable_excluded(command: Any) -> bool:
        qualified_name = str(getattr(command, "qualified_name", "")).casefold()
        root_name = qualified_name.split(" ", 1)[0]
        cog = getattr(command, "cog", None) or getattr(command, "binding", None)
        module = getattr(cog.__class__, "__module__", "") if cog is not None else ""
        return (
            root_name
            in {
                "enable",
                "disable",
                "invite",
                "about",
                "help",
                "settings",
                "tracking",
                "logging",
                "dev",
            }
            or qualified_name.startswith(("logging-delete", "tracking-delete"))
            or root_name == "jsk"
            or module.startswith("extensions.owner")
            or module.startswith("extensions.jishaku")
        )

    @staticmethod
    def _global_disable_excluded(command: Any) -> bool:
        """Keep the owner controls available for recovering disabled commands."""

        qualified_name = str(getattr(command, "qualified_name", "")).casefold()
        root_name = qualified_name.split(" ", 1)[0]
        cog = getattr(command, "cog", None) or getattr(command, "binding", None)
        module = getattr(cog.__class__, "__module__", "") if cog is not None else ""
        return root_name == "dev" or module.startswith("extensions.owner")

    @staticmethod
    def _command_cog_name(command: Any) -> str | None:
        """Return a stable case-folded cog name for text or app commands."""

        cog = getattr(command, "cog", None) or getattr(command, "binding", None)
        if cog is None:
            return None
        name = getattr(cog, "__cog_name__", None) or cog.__class__.__name__
        return str(name).casefold()

    def resolve_command_name(self, value: str) -> commands.Command | None:
        """Resolve a text name or a published slash path to the same stored command."""
        name = " ".join(value.strip().strip("`").casefold().split())
        if not name.startswith("/") and (command := self.get_command(name)):
            return command
        path = name.removeprefix("/")
        for app in self.tree.walk_commands():
            if app.qualified_name == path:
                return getattr(app, "wrapped", None)
        return None

    def _globally_disabled_target(self, command: Any) -> str | None:
        """Return the global restriction matching *command*, if any."""

        if self._global_disable_excluded(command):
            return None

        qualified_name = str(getattr(command, "qualified_name", "")).casefold()
        parts = qualified_name.split()
        for index in range(len(parts), 0, -1):
            target = " ".join(parts[:index])
            if target in self.db_cache.globally_disabled_commands:
                return target

        cog_name = self._command_cog_name(command)
        if cog_name and cog_name in self.db_cache.globally_disabled_cogs:
            return f"{cog_name} cog"
        return None

    async def _check_app_command_disabled(
        self, interaction: discord.Interaction[Any]
    ) -> bool:
        """Apply owner command and user blocks to application commands."""

        command = interaction.command
        if command is None:
            return True
        user_id = getattr(interaction.user, "id", None)
        if user_id in self.db_cache.globally_blocked_users:
            if (
                interaction.type != discord.InteractionType.autocomplete
                and not interaction.response.is_done()
            ):
                await interaction.response.send_message(
                    "You are blocked from using Fishie commands.",
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            return False

        target = self._globally_disabled_target(command)
        if target is None:
            return True
        if (
            interaction.type != discord.InteractionType.autocomplete
            and not interaction.response.is_done()
        ):
            await interaction.response.send_message(
                f"The `{target}` command is disabled globally.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        return False

    async def _check_command_disabled(self, ctx: commands.Context[Fishie]) -> bool:
        if getattr(ctx, "_skip_command_disable_check", False):
            return True
        if ctx.command is None:
            return True

        if ctx.author.id in self.db_cache.globally_blocked_users:
            raise commands.CheckFailure("You are blocked from using Fishie commands.")

        target = ctx.command
        # A service choice now replaces the old /notify action service leaf.
        if ctx.interaction and target.qualified_name.startswith("notify "):
            service = ctx.interaction.namespace.service
            if service in ("anime", "twitch"):
                target = self.get_command(f"{target.qualified_name} {service}") or target
        globally_disabled = self._globally_disabled_target(target)
        if globally_disabled is not None:
            raise commands.CheckFailure(
                f"The `{globally_disabled}` command is disabled globally."
            )

        if ctx.guild is None:
            return True
        if self._command_disable_excluded(ctx.command):
            return True

        qualified_name = target.qualified_name.casefold()
        parts = qualified_name.split()
        channel_id = getattr(ctx.channel, "id", 0)
        for index in range(len(parts), 0, -1):
            command_name = " ".join(parts[:index])
            if (
                ctx.guild.id,
                command_name,
                channel_id,
            ) in self.db_cache.disabled_commands or (
                ctx.guild.id,
                command_name,
                0,
            ) in self.db_cache.disabled_commands:
                raise commands.CheckFailure(
                    f"The `{command_name}` command is disabled in this channel."
                )
        return True

    async def _check_tracking_consent(self, ctx: commands.Context[Fishie]) -> bool:
        """Gate hybrid app commands that expose saved non-game history.

        Text commands are intercepted in :meth:`invoke`, while hybrid app
        commands run through ``Command.prepare`` directly.  This global check
        covers that second path without changing individual command callbacks.
        """
        if (
            ctx.interaction is None
            or ctx.command is None
            or ctx.author.bot
            or not command_requires_tracking_consent(ctx.command)
            or self.db_cache.tracking_consent_given(ctx.author.id)
            or ctx.author.id in self.db_cache.tracking_disabled_users
        ):
            return True

        view = TrackingConsentView(ctx)
        view.message = await ctx.send(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        raise TrackingConsentRequired()

    async def _check_app_tracking_consent(
        self, interaction: discord.Interaction[Fishie]
    ) -> bool:
        """Gate app-command views of saved non-game history.

        Text commands are gated in :meth:`invoke`. App commands bypass that
        method, so their leaf commands receive this check after extensions
        load. The consent prompt is ephemeral and does not expose the
        original command until the user explicitly accepts it.
        """
        command = interaction.command
        if (
            command is None
            or interaction.user.bot
            or not command_requires_tracking_consent(command)
            or self.db_cache.tracking_consent_given(interaction.user.id)
            or interaction.user.id in self.db_cache.tracking_disabled_users
        ):
            return True

        view = TrackingConsentView(bot=self, user_id=interaction.user.id)
        await interaction.response.send_message(
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            view.message = await interaction.original_response()
        except discord.HTTPException:
            view.message = None
        # Pure app commands use the app-command check failure path. Hybrid
        # commands are stopped by ``_check_tracking_consent`` before this
        # leaf check is reached.
        return False

    def prepare_app_command(self, command: Any) -> None:
        """Apply the same checks to both startup and staged registrations."""

        def visit(command: Any) -> None:
            if isinstance(command, app_commands.Group):
                for child in command.commands:
                    visit(child)
                return
            # Hybrid app commands already pass through the global Context
            # check, which raises the ignored internal stop after responding.
            # Registering a second app check would turn that into a visible
            # ``HybridCommandError``.
            if getattr(command, "wrapped", None) is not None:
                return
            if not command_requires_tracking_consent(command):
                return
            if getattr(command, "_fishie_tracking_check", False):
                return
            command.add_check(self._check_app_tracking_consent)
            setattr(command, "_fishie_tracking_check", True)

        visit(command)
        describe_missing_app_parameters(command)

    async def invoke(self, ctx: commands.Context[Fishie]) -> None:
        if ctx.command is None:
            await super().invoke(ctx)
            return
        name = ctx.command.qualified_name
        if name == "dev":
            sub = ctx.view.buffer[ctx.view.index:].strip().split(maxsplit=1)
            if sub:
                name = f"dev {sub[0]}"
        # A restart must not wait on itself. This still runs normal owner checks.
        if name in {"reload", "dev restart", "shutdown"}:
            await self._invoke_checked(ctx)
        elif not self.operations.accepting:
            if name in _DRAIN_CONTROLS:
                await self._invoke_checked(ctx)
            else:
                await ctx.send(str(Draining()))
        else:
            with self.operations.track("commands"):
                await self._invoke_checked(ctx)

    async def _invoke_checked(self, ctx: commands.Context[Fishie]) -> None:
        if (
            ctx.command is not None
            and not ctx.author.bot
            and command_requires_tracking_consent(ctx.command)
            and not self.db_cache.tracking_consent_given(ctx.author.id)
            and ctx.author.id not in self.db_cache.tracking_disabled_users
        ):
            view = TrackingConsentView(ctx)
            view.message = await ctx.send(
                view=view,
                ephemeral=ctx.interaction is not None,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await super().invoke(ctx)

    # thanks leo
    async def on_message_edit(
        self, before: discord.Message, after: discord.Message
    ) -> None:
        if before.content != after.content:
            await self.process_commands(after)

    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        _repr_regex = f"<extensions\\.context bound to message \\({payload.channel_id}-{payload.message_id}-[0-9]+\\)>"
        pattern = re.compile(_repr_regex)
        messages = {r: m for r, m in self.messages.items() if pattern.fullmatch(r)}
        for _repr, message in messages.items():
            try:
                await message.delete()
            except discord.HTTPException:
                pass
            try:
                del self.messages[_repr]
            except KeyError:
                pass

    _secrets: set[str] | None = None

    def _build_secrets(self) -> set[str]:
        from utils.credentials import configured_secrets

        return configured_secrets(self.config)

    def redact(self, text: str) -> str:
        if self._secrets is None:
            self._secrets = self._build_secrets()
        for secret in sorted(self._secrets, key=len, reverse=True):
            text = text.replace(secret, "[REDACTED]")
        return text

    def too_big(self, text: str) -> discord.File:
        s = StringIO()
        s.write(text)
        s.seek(0)
        file = discord.File(s, "large.txt")  # type: ignore
        return file

    def _error_invocation_details(
        self,
        *,
        context: Any | None = None,
        interaction: discord.Interaction | None = None,
        event: str | None = None,
        event_args: tuple[Any, ...] = (),
    ) -> tuple[str, str | None, str | None, str | None, str | None]:
        """Return source, author, subject, ID, and invocation text for an error."""
        interaction = interaction or getattr(context, "interaction", None)
        command = getattr(getattr(context, "command", None), "qualified_name", None)
        message = getattr(context, "message", None)
        author = getattr(context, "author", None)
        subject: object | None = None
        invocation: str | None = None

        if message is not None:
            invocation = str(command or "Text command")

        if interaction is not None:
            author = author or getattr(interaction, "user", None)
            app_invocation = _interaction_invocation(interaction, command)
            if invocation is None:
                invocation = app_invocation
            source = "Component interaction" if context is not None else "Interaction"
            if command:
                source += f" ({command})"
        elif context is not None:
            source = "Text command"
            if command:
                source += f" ({command})"
        elif event:
            source = f"Event: {event}"
        else:
            source = "Background task"

        for argument in event_args:
            if isinstance(argument, discord.Message):
                author = author or argument.author
                continue
            if isinstance(argument, discord.Interaction):
                author = author or argument.user
                if invocation is None:
                    invocation = _interaction_invocation(argument)
                continue
            if isinstance(argument, (discord.Member, discord.User)):
                subject = subject or argument

        if event and not source.startswith("Event:"):
            source = f"Event: {event}"

        author_name = _error_user_name(author)
        subject_name = _error_user_name(subject)
        author_id = str(getattr(author, "id", "")) if author is not None else None
        return source, author_name, subject_name, author_id, invocation

    async def log_error(
        self,
        error: Exception | commands.CommandError | BaseException,
        *,
        context: Any | None = None,
        interaction: discord.Interaction | None = None,
        event: str | None = None,
        event_args: tuple[Any, ...] = (),
    ) -> None:
        excinfo = "".join(
            traceback.format_exception(
                type(error), error, error.__traceback__, chain=True
            )
        )

        excinfo = _redact_error_text(excinfo, self.redact)
        source, author_name, subject_name, author_id, invocation = (
            self._error_invocation_details(
                context=context,
                interaction=interaction,
                event=event,
                event_args=event_args,
            )
        )
        source = _error_inline(source, self.redact)
        author_text = (
            f"{_error_inline(author_name, self.redact)} (`{author_id}`)"
            if author_name and author_id
            else "Unavailable"
        )
        subject_text = (
            _error_inline(subject_name, self.redact) if subject_name else None
        )
        invocation = discord.utils.escape_mentions(
            _redact_error_text(invocation or "Unavailable", self.redact)
        )
        if len(invocation) > ERROR_INVOCATION_LIMIT:
            invocation = invocation[: ERROR_INVOCATION_LIMIT - 1].rstrip() + "…"

        chunks = _error_chunks(excinfo)
        # Keep the inline report comfortably below Discord's aggregate text
        # limit. The complete traceback is attached whenever it does not fit.
        visible_chunk_count = 1
        children: list[discord.ui.Item] = [
            discord.ui.TextDisplay("## Fishie error report"),
            discord.ui.TextDisplay(
                "\n".join(
                    [
                        f"**Source:** {source}",
                        f"**Author:** {author_text}",
                        *([f"**Subject:** {subject_text}"] if subject_text else []),
                    ]
                )
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(f"### Invocation\n{_error_code_block(invocation)}"),
            discord.ui.Separator(),
        ]
        # The useful FFmpeg line and the subprocess note are at the end of a
        # chained traceback. Show that tail inline and send the complete report
        # as a separate webhook attachment below. Sending the file separately
        # avoids Discord treating it as part of an invalid Components V2 body.
        visible_chunks = chunks[:visible_chunk_count]
        if len(chunks) > visible_chunk_count:
            visible_chunks = [chunks[-1]]
        for index, chunk in enumerate(visible_chunks):
            heading = "### Full error\n" if index == 0 else ""
            children.append(discord.ui.TextDisplay(heading + _error_code_block(chunk)))
        include_traceback_file = len(chunks) > visible_chunk_count
        if include_traceback_file:
            children.append(
                discord.ui.TextDisplay(
                    "-# The complete traceback is attached as `large.txt`."
                )
            )

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(
            discord.ui.Container(*children, accent_color=discord.Color.red().value)
        )

        if self.error_logs is None:
            self.logger.error("Error webhook is not initialized; cannot send report")
            return

        try:
            await self.error_logs.send(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if include_traceback_file:
                await self.error_logs.send(
                    content="Full Fishie traceback attached as `large.txt`.",
                    file=self.too_big(excinfo),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.HTTPException:
            # A malformed/oversized Components V2 payload must not hide the
            # original exception. Retry as a short plain webhook message and
            # recreate the attachment because the first request may consume
            # its file stream before Discord rejects the payload.
            self.logger.exception("Failed to send component error report")
            fallback = (
                "Fishie error report (plain fallback)\n"
                f"Source: {source}\n"
                f"Author: {author_text}\n"
                f"Invocation: {invocation}"
            )[:1900]
            try:
                await self.error_logs.send(
                    content=fallback,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                if include_traceback_file:
                    await self.error_logs.send(
                        content="Full Fishie traceback attached as `large.txt`.",
                        file=self.too_big(excinfo),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
            except Exception:
                self.logger.exception("Failed to send plain error report fallback")
        except asyncpg.UndefinedTableError:
            self.logger.exception("Failed to send error report")

    async def on_error(self, event: str, *args: Any, **kwargs: Any) -> None:
        _, error, _ = sys.exc_info()
        if not error:
            raise

        self.logger.info(f"Event {event} errored")

        self.logger.error(
            "Event %s failed",
            event,
            exc_info=(type(error), error, error.__traceback__),
        )

        await self.log_error(
            error,
            event=event,
            event_args=(*args, *kwargs.values()),
        )

        return await super().on_error(event, *args, **kwargs)

    async def add_cog(self, cog: commands.Cog, /, **kwargs: Any) -> None:
        self.service_state.bind(cog)
        await super().add_cog(cog, **kwargs)

    async def load_extensions(self):
        required = {
            "extensions.context",
            "extensions.currency",
            "extensions.events",
            "extensions.logging",
            "extensions.moderation",
            "extensions.search",
            "extensions.settings",
            "extensions.tools",
        }
        failed_required: list[str] = []
        for ext in self._extensions:
            try:
                await self.load_extension(ext)
                self.logger.info(f"Loaded extension: {ext}")
            except Exception:
                self.logger.exception(f"Failed to load extension: {ext}")
                if ext in required:
                    failed_required.append(ext)
                continue
        if failed_required:
            raise RuntimeError(
                "Required extensions failed to load: " + ", ".join(failed_required)
            )

    async def unload_extensions(self):
        for ext in tuple(self.extensions):
            try:
                await self.unload_extension(ext)
                self.logger.info(f"Unloaded extension: {ext}")
            except Exception:
                self.logger.exception(f"Failed to unload extension: {ext}")
                continue

    def apply_command_checks(self) -> None:
        for cog in self.cogs.values():
            for command in cog.get_app_commands():
                self.prepare_app_command(command)
        if isinstance(self.tree, FishieCommandTree):
            self.tree.organize()
            for root in self.tree.get_commands():
                if isinstance(root, (app_commands.Command, app_commands.Group)):
                    self.prepare_app_command(root)

    async def setup_hook(self) -> None:
        await self.reload_manager.initialize()
        async with self.pool.acquire() as connection:
            await check_database(connection)
            await encrypt_logger_credentials(connection)

        self._status_rotation_index = random.randrange(len(ROTATING_STATUSES))
        initial_status: str | None = None
        for _ in range(len(ROTATING_STATUSES)):
            initial_status = await self._format_rotating_status(
                ROTATING_STATUSES[self._status_rotation_index]
            )
            if initial_status is not None:
                break
            self._status_rotation_index = (self._status_rotation_index + 1) % len(
                ROTATING_STATUSES
            )
        if initial_status is None:
            # There are normally many static statuses, but keep startup safe
            # if the list is ever changed to contain only data-dependent ones.
            initial_status = "fish help"
        self.activity = discord.CustomActivity(name=initial_status)

        self.error_logs = discord.Webhook.from_url(
            self.config["webhooks"]["error_logs"], session=self.session
        )

        await self.load_extensions()
        self.apply_command_checks()
        if not is_legacy_instance(self):
            try:
                await reconcile_stat_badges(self.pool, bot_id=self.active_bot_id)
            except Exception:
                # A missing/partially migrated badge schema must not prevent the
                # bot from starting. The next stats refresh retries reconciliation.
                self.logger.exception("Could not reconcile stat badges at startup")
        await self.populate_cache()
        from core.deletions import privacy_listener
        self._privacy_listener_task = asyncio.create_task(privacy_listener(self), name="privacy-listener")
        await update_pokemon(self)
        self.logger.info(f"Added {len(self.pokemon):,} pokemon")
        self._status_rotation_task = asyncio.create_task(
            self._rotate_statuses(), name="fishie-status-rotation"
        )
        from .app_sync import sync_if_changed
        from .control import Control

        await sync_if_changed(self)
        self._control = Control(self.instance, self.reload_manager.execute)
        await self._control.start()

    async def _rotate_statuses(self) -> None:
        """Rotate the public custom status without changing the mobile identify."""
        delay = 0
        while not self.is_closed():
            await asyncio.sleep(delay)
            if self.is_closed():
                return
            try:
                await self.wait_until_ready()
                for _ in range(len(ROTATING_STATUSES)):
                    self._status_rotation_index = (self._status_rotation_index + 1) % len(
                        ROTATING_STATUSES
                    )
                    status_name = await self._format_rotating_status(
                        ROTATING_STATUSES[self._status_rotation_index]
                    )
                    if status_name is not None:
                        break
                else:
                    delay = 60
                    continue
                activity = discord.CustomActivity(name=status_name)
                async with asyncio.timeout(30):
                    await self.change_presence(activity=activity)
                self.activity = activity
                delay = STATUS_ROTATION_INTERVAL
                self.logger.info("Rotating custom status updated: %s", status_name)
            except Exception:
                delay = 60
                self.logger.warning(
                    "Could not update the rotating custom status; retrying in 60 seconds",
                    exc_info=True,
                )

    async def _format_rotating_status(self, template: str) -> str | None:
        """Render dynamic values used by rotating custom statuses."""

        needs_command_totals = "{commands_ran" in template
        needs_most_used = "{command_name" in template
        if not needs_command_totals and not needs_most_used:
            return template

        try:
            today = datetime.datetime.now(datetime.timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            queries: list[Awaitable[Any]] = []
            if needs_command_totals:
                queries.extend(
                    (
                        self.pool.fetchval("SELECT COUNT(*) FROM command_logs"),
                        self.pool.fetchval(
                            "SELECT COUNT(*) FROM command_logs WHERE created_at >= $1",
                            today,
                        ),
                    )
                )
            if needs_most_used:
                # Group by the complete qualified command name so nested
                # commands are counted independently, then select the most
                # frequently used one. Empty/NULL command rows are ignored.
                queries.append(
                    self.pool.fetchval(
                        "SELECT ("
                        "SELECT LOWER(BTRIM(command)) FROM command_logs "
                        "WHERE created_at >= $1 AND command IS NOT NULL "
                        "AND BTRIM(command) <> '' "
                        "GROUP BY LOWER(BTRIM(command)) "
                        "ORDER BY COUNT(*) DESC, LOWER(BTRIM(command)) ASC "
                        "LIMIT 1)",
                        today,
                    )
                )
            async with asyncio.timeout(10):
                results = await asyncio.gather(*queries)
            result_index = 0
            total = today_count = 0
            most_used_command: str | None = None
            if needs_command_totals:
                total = int(results[result_index] or 0)
                today_count = int(results[result_index + 1] or 0)
                result_index += 2
            if needs_most_used:
                raw_command = results[result_index]
                if raw_command is None:
                    # A data-dependent status should not be shown until at
                    # least one command has been recorded today.  Returning
                    # None lets the rotation skip this entry cleanly.
                    return None
                most_used_command = str(raw_command)
            values = {
                "commands_ran": total,
                "commands_ran_today": today_count,
                "command_name": most_used_command,
            }
            return template.format(**values)
        except Exception:
            self.logger.exception("Could not render dynamic rotating status")
            return None

    async def on_ready(self):
        if self._status_rotation_task is None or self._status_rotation_task.done():
            previous_task = self._status_rotation_task
            if previous_task is not None and not previous_task.cancelled():
                error = previous_task.exception()
                if error is not None:
                    self.logger.error("Status rotation stopped unexpectedly: %r", error)
            self._status_rotation_task = asyncio.create_task(
                self._rotate_statuses(), name="fishie-status-rotation"
            )
        # Cache bot accounts from the ready member cache so synchronous
        # history checks can treat them as public without extra API calls.
        if self.user is not None:
            self.db_cache.remember_user(self.user.id, is_bot=True)
        for guild in self.guilds:
            for member in guild.members:
                if member.bot:
                    self.db_cache.remember_user(member.id, is_bot=True)
        if not hasattr(self, "start_time"):
            self.start_time = discord.utils.utcnow()
            self.logger.info(f"Logged into {str(self.user)}")
        if not self._restart_message_checked:
            try:
                await self._complete_recent_restart()
            except asyncpg.PostgresError:
                self.logger.exception("Could not read the saved restart message")
            else:
                self._restart_message_checked = True

    async def _complete_recent_restart(self) -> None:
        record = await self.pool.fetchrow("""
            SELECT channel_id, message_id, requested_at
            FROM bot_restart_state
            WHERE singleton = TRUE
            """)
        if record is None:
            return

        now = discord.utils.utcnow()
        requested_at = record["requested_at"]
        if requested_at.tzinfo is None:
            requested_at = requested_at.replace(tzinfo=datetime.UTC)
        if now - requested_at > datetime.timedelta(minutes=15):
            await self.pool.execute(
                "DELETE FROM bot_restart_state WHERE singleton = TRUE"
            )
            return

        try:
            channel = self.get_channel(record["channel_id"])
            if channel is None:
                channel = await self.fetch_channel(record["channel_id"])
            if not isinstance(channel, Messageable):
                raise TypeError("Restart message channel is not messageable")
            message = await channel.fetch_message(record["message_id"])
            elapsed = max(0.0, (now - requested_at).total_seconds())
            if elapsed < 60:
                duration = f"{elapsed:.1f} seconds"
            else:
                minutes, seconds = divmod(round(elapsed), 60)
                duration = f"{minutes}m {seconds}s"
            await message.edit(
                content=f"Fishie is back online. Restart took {duration}.", embed=None
            )
        except (discord.DiscordException, TypeError):
            self.logger.exception("Could not update the saved restart message")
        finally:
            await self.pool.execute(
                "DELETE FROM bot_restart_state WHERE singleton = TRUE"
            )

    async def fetch_message(
        self, *, message: Union[str, int], channel: Optional[Messageable] = None
    ) -> discord.Message:
        if isinstance(message, int):
            if channel is None:
                raise TypeError("Channel is required when providing message ID")

            return await channel.fetch_message(message)

        msg_match = MESSAGE_RE.match(message)

        if msg_match:
            _channel = self.get_channel(int(msg_match.group(2)))

            if _channel is None:
                raise commands.ChannelNotFound(msg_match.group(2))

            if not isinstance(_channel, Messageable):
                raise TypeError("Channel is not messageable")

            return await _channel.fetch_message(int(msg_match.group(3)))

        raise ValueError("Could not find channel with provided arguments, try again.")

    async def get_context(
        self,
        message: discord.Message | discord.Interaction[Fishie],
        *,
        cls: Optional[Type[FCT]] = None,
    ) -> Context | commands.Context[Fishie]:
        new_cls = cls or self.context_cls
        ctx = await super().get_context(message, cls=new_cls)
        # Accept the spaced name without creating a second command tree or
        # bypassing subcommand permissions, cooldowns or command disables.
        if ctx.command is None and (ctx.invoked_with or "").casefold() == "voice":
            ctx.view.skip_ws()
            if ctx.view.get_word().casefold() == "master":
                ctx.command = self.get_command("voicemaster")
                ctx.invoked_with = "voicemaster"
        # Preserve the old playback prefixes while keeping one implementation
        # (and one set of checks) for each music command.
        if isinstance(message, discord.Message) and ctx.command and ctx.command.name in {
            "voicemaster", "music", "queue"
        }:
            root = ctx.command.name
            start = ctx.view.index
            ctx.view.skip_ws()
            sub = ctx.view.get_word().casefold()
            if root == "voicemaster" and sub == "pause":
                ctx.command = self.get_command("pause")  # Legacy pause toggles.
                ctx.invoked_with = "pause"
            else:
                ctx.view.index = start
                if sub and (root == "queue" or not self.get_command(f"{root} {sub}")):
                    if self.get_command(f"music queue {sub}"):
                        ctx.command = self.get_command("music queue")
                        ctx.invoked_with = "queue"
                    elif root == "voicemaster" and self.get_command(f"music {sub}"):
                        ctx.command = self.get_command("music")
                        ctx.invoked_with = "music"
        return ctx

    async def close(self) -> None:
        if self._control is not None:
            await self._control.close()
        await self.reload_manager.close()
        status_task = self._status_rotation_task
        self._status_rotation_task = None
        if status_task is not None and not status_task.done():
            status_task.cancel()
            try:
                await status_task
            except asyncio.CancelledError:
                pass
        if self._resources_closed:
            await super().close()
            return
        self._resources_closed = True
        privacy_task = getattr(self, "_privacy_listener_task", None)
        if privacy_task is not None:
            privacy_task.cancel()
            await asyncio.gather(privacy_task, return_exceptions=True)
        self.logger.info("Logging out")
        # Flush the Fun cog's write-behind click counters/rewards before the
        # database pool is closed.  Cog unload is synchronous, so relying on a
        # task scheduled from ``cog_unload`` could lose the last minute of
        # clicks during a restart.
        fun = self.get_cog("Fun")
        flush_click_cache = cast(
            Callable[[], Awaitable[Any]] | None,
            getattr(fun, "flush_click_cache", None),
        )
        if flush_click_cache is not None:
            try:
                await flush_click_cache()
            except Exception:
                self.logger.exception("Failed to flush click cache during shutdown")
        await self.unload_extensions()
        await self.close_sessions()
        await super().close()

    async def close_sessions(self):
        await self.lastfm_reads.close()
        await self.pool.close()
        self.logger.info("Closed Postgres session")
        await self.session.close()
        self.logger.info("Closed aiohttp session")

    async def refresh_account_cache(self, user_id: int) -> None:
        """Refresh cached Last.fm and AniList names after an account change."""
        row = await self.pool.fetchrow(
            "SELECT lastfm, anilist FROM accounts WHERE user_id = $1", user_id
        )
        self.db_cache.update_accounts(
            user_id,
            last_fm=row["lastfm"] if row else None,
            anilist=row["anilist"] if row else None,
        )

    def get_user_color(
        self, user_id: int, default: int | discord.Colour | None = None
    ) -> discord.Colour:
        """Return a user's equipped colour, falling back to Fishie's default."""

        fallback = (
            self.embedcolor
            if default is None
            else int(getattr(default, "value", default))
        )
        entry = self.db_cache.get_user_color(int(user_id))
        raw_value = entry.get("hex_value") if entry is not None else None
        try:
            if raw_value is not None:
                if isinstance(raw_value, str):
                    text = raw_value.strip().lstrip("#")
                    raw_value = int(text, 16)
                return discord.Colour(int(raw_value))
        except (TypeError, ValueError):
            self.logger.warning("Ignoring invalid cached colour for user %s", user_id)
        return discord.Colour(fallback)

    def user_embed_color(self, user_id: int | None) -> discord.Colour:
        """Return the colour to use for embeds associated with a user."""

        if user_id is None:
            return discord.Colour(self.embedcolor)
        return self.get_user_color(int(user_id))

    async def populate_cache(self):
        # Keep the live policy intact until every query succeeds.
        cache = copy.deepcopy(self.db_cache)
        cached_roblox_templates = self.cached_roblox_templates.copy()
        cached_mudae_consent = self.cached_mudae_consent.copy()
        cached_honeypots = self.cached_honeypots.copy()
        cached_banned_ips = self.cached_banned_ips.copy()
        cache.prefixes.clear()
        cache.opted_out.clear()
        cache.auto_downloads.clear()
        cache.auto_uploads.clear()
        cache.auto_upload_media.clear()
        cache.hourly_posts.clear()
        cache.hourly_post_media.clear()
        cache.hourly_post_intervals.clear()
        cache.hourly_post_next_at.clear()
        cache.hourly_post_blocks.clear()
        cache.poketwo_guilds.clear()
        cache.poketwo_channels.clear()
        cache.auto_reaction_guilds.clear()
        cache.auto_reaction_targets.clear()
        cache.auto_reaction_channels.clear()
        cache.nsfw_covers.clear()
        cache.user_colors.clear()
        cache.pinboard.clear()
        cache.lastfm.clear()
        cache.anilist.clear()
        cache.user_badges.clear()
        cache.boards.clear()
        cache.board_blocks.clear()
        cache.disabled_commands.clear()
        cache.globally_disabled_commands.clear()
        cache.globally_disabled_cogs.clear()
        cache.globally_blocked_users.clear()
        cache.tracking_disabled_users.clear()
        cache.private_history_users.clear()
        cache.public_history_users.clear()
        cache.bot_users.clear()
        cache.known_non_bot_users.clear()
        cache.game_tracking_disabled_users.clear()
        cache.currency_tracking_disabled_users.clear()
        cache.private_game_history_users.clear()
        cache.public_game_history_users.clear()
        cache.guild_tracking_disabled.clear()
        cache.private_guild_history.clear()
        cache.tracking_consent_users.clear()
        cache.reaction_tracking_users.clear()
        cache.message_tracking_users.clear()
        cached_roblox_templates.clear()
        cached_mudae_consent.clear()
        cached_honeypots.clear()
        cached_banned_ips.clear()

        # Reputation XP bonuses are shared by Fishie and imported Tatsu
        # events.  Load only the active UTC day/week once at startup, then
        # reputation.py updates these sets as new events arrive.
        now = datetime.datetime.now(datetime.timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - datetime.timedelta(days=(day_start.weekday() + 1) % 7)
        cache.reset_reputation_bonus_cache(now)
        reputation_events = await self.pool.fetch(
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
                cache.add_reputation_user_bonus(
                    row["giver_id"], row["source"], now
                )
            else:
                cache.add_reputation_guild_bonus(
                    row["giver_id"], row["source"], now
                )
        self.logger.info(
            "Cached %d reputation user bonus giver(s) and %d guild bonus giver(s)",
            len(cache.reputation_user_bonus_givers),
            len(cache.reputation_guild_bonus_givers),
        )

        prefixes = await self.pool.fetch("""SELECT * FROM guild_prefixes""")

        for record in prefixes:
            guild_id = record["guild_id"]
            prefix = record["prefix"]
            cache.add_prefix(guild_id, prefix)
            self.logger.info(f'Added prefix "{prefix}" to "{guild_id}"')

        disabled_commands = await self.pool.fetch(
            "SELECT guild_id, command, channel_id FROM command_disables"
        )
        for row in disabled_commands:
            cache.add_disabled_command(
                row["guild_id"], row["command"], row["channel_id"]
            )

        global_command_disables = await self.pool.fetch(
            "SELECT target, target_type FROM global_command_disables"
        )
        for row in global_command_disables:
            target = str(row["target"]).casefold()
            if row["target_type"] == "cog":
                cache.globally_disabled_cogs.add(target)
            else:
                cache.globally_disabled_commands.add(target)

        global_user_blocks = await self.pool.fetch(
            "SELECT user_id FROM global_user_blocks"
        )
        cache.globally_blocked_users.update(
            int(row["user_id"]) for row in global_user_blocks
        )

        opted_out = await self.pool.fetch("SELECT * FROM opted_out")
        for row in opted_out:
            for item in row["items"]:
                user_id = row["user_id"]
                cache.add_opt_out(user_id, item)

                self.logger.info(f'Added "{item}" to opted out for user "{user_id}"')

        guild_opted_out = await self.pool.fetch("SELECT * FROM guild_opted_out")
        for row in guild_opted_out:
            for item in row["items"]:
                guild_id = row["guild_id"]
                cache.add_opt_out(guild_id, item)
                self.logger.info(f'Added "{item}" to opted out for guild "{guild_id}"')

        user_privacy_settings = await self.pool.fetch("""
            SELECT
                user_id,
                tracking_enabled,
                history_public,
                game_tracking_enabled,
                game_history_public,
                currency_tracking_enabled,
                tracking_consent
            FROM user_settings
            """)
        for row in user_privacy_settings:
            user_id = row["user_id"]
            if not row["tracking_enabled"]:
                cache.tracking_disabled_users.add(user_id)
            cache.set_history_public(user_id, bool(row["history_public"]))
            if not row["game_tracking_enabled"]:
                cache.game_tracking_disabled_users.add(user_id)
            if not row.get("currency_tracking_enabled", True):
                cache.currency_tracking_disabled_users.add(user_id)
            cache.set_game_history_public(
                user_id, bool(row["game_history_public"])
            )
            if row["tracking_consent"]:
                cache.set_tracking_consent(user_id)

        reaction_tracking = await self.pool.fetch(
            "SELECT user_id FROM reaction_tracking WHERE enabled = TRUE"
        )
        for row in reaction_tracking:
            cache.enable_reaction_tracking(row["user_id"])

        for row in await self.pool.fetch(
            "SELECT user_id, include_history FROM message_tracking WHERE enabled"
        ):
            cache.message_tracking_users[row["user_id"]] = row["include_history"]

        guild_settings = await self.pool.fetch("SELECT * FROM guild_settings")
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
                cache.guild_tracking_disabled.add(guild_id)
            cache.set_guild_history_public(
                guild_id, bool(row["history_public"])
            )

            if adl:
                cache.add_adl(adl)
                self.logger.info(
                    f'Added auto download channel "{adl}" to guild "{guild_id}"'
                )

            if auto_upload:
                cache.add_auto_upload(auto_upload, auto_upload_types)
                self.logger.info(
                    f'Added auto upload channel "{auto_upload}" to guild "{guild_id}"'
                )

            if pinboard:
                cache.add_pinboard(guild_id, pinboard)
                self.logger.info(
                    f'Added Pinboard channel "{pinboard}" to guild "{guild_id}"'
                )

            if poketwo:
                cache.add_poketwo(guild_id)
                cache.set_poketwo_channel(guild_id, poketwo_channel)
                self.logger.info(f'Added auto poketwo solving to guild "{guild_id}"')

            if auto_reactions:
                cache.add_reaction_guilds(guild_id)
                # A missing target row means the rule applies server-wide.
                # The legacy column is still loaded for databases that have
                # not yet run the multi-channel migration.
                cache.set_auto_reaction_channel(
                    guild_id, auto_reactions_channel
                )
                self.logger.info(f'Added auto media reactions to guild "{guild_id}"')

        # Multi-channel reaction targets are kept separately from the legacy
        # guild_settings column.  Loading them after the legacy values lets
        # the new table take precedence while preserving old installations.
        try:
            reaction_targets = await self.pool.fetch(
                "SELECT guild_id, channel_id FROM guild_auto_reaction_channels"
            )
        except Exception:
            # Older databases may not have the optional table until the next
            # migration.  Keep the legacy cache in that case.
            reaction_targets = []
        for target in reaction_targets:
            cache.add_auto_reaction_channel(
                target["guild_id"], target["channel_id"]
            )

        # Hourly-post settings live in their own table, so load them
        # independently of ``guild_settings``.  A guild that only enables
        # hourly posts must not need an unrelated server setting row to have
        # its scheduler restored after a restart.
        hourly_posts = await self.pool.fetch(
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
            cache.set_hourly_posts(
                guild_id,
                hourly["channel_id"],
                hourly_types,
                int(hourly.get("interval_minutes") or 60),
                hourly.get("next_post_at"),
            )

        hourly_blocks = await self.pool.fetch(
            "SELECT guild_id, user_id FROM guild_hourly_post_blocks"
        )
        for blocked in hourly_blocks:
            cache.add_hourly_post_block(blocked["guild_id"], blocked["user_id"])

        board_rows = await self.pool.fetch(
            "SELECT guild_id, board_type, channel_id, enabled, threshold, "
            "allow_nsfw, emoji_name, emoji_id, emoji_animated, emoji_set_by "
            "FROM guild_boards"
        )
        for board in board_rows:
            cache.set_board(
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

        board_blocks = await self.pool.fetch(
            "SELECT guild_id, board_type, target_type, target_id "
            "FROM guild_board_blocks"
        )
        for blocked in board_blocks:
            cache.add_board_block(
                blocked["guild_id"],
                blocked["board_type"],
                blocked["target_type"],
                blocked["target_id"],
            )

        accounts = await self.pool.fetch(
            "SELECT user_id, lastfm, anilist FROM accounts"
        )
        for row in accounts:
            user_id: int = row["user_id"]
            last_fm: Optional[str] = row["lastfm"]
            anilist: Optional[str] = row["anilist"]
            cache.update_accounts(user_id, last_fm=last_fm, anilist=anilist)
            if last_fm:
                self.logger.info(
                    f'Added last.fm account "{last_fm}" to user "{user_id}"'
                )
            if anilist:
                self.logger.info(
                    f'Added AniList account "{anilist}" to user "{user_id}"'
                )

        user_badges = await self.pool.fetch("""
            SELECT user_id, emoji_name, emoji_id, is_custom, animated,
                   badge_key, text, created_at
            FROM user_badges
            WHERE active
            ORDER BY id
            """)
        for row in user_badges:
            user_id = int(row["user_id"])
            cache.user_badges.setdefault(user_id, []).append(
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

        user_colors = await self.pool.fetch("""
            SELECT user_id, color_key, hex_value
            FROM user_colors
            WHERE active AND equipped
            """)
        for row in user_colors:
            try:
                cache.set_user_color(
                    int(row["user_id"]),
                    str(row["color_key"]),
                    str(row["hex_value"]),
                )
            except (TypeError, ValueError):
                self.logger.warning(
                    "Ignoring invalid equipped user color for user %s",
                    row.get("user_id") if hasattr(row, "get") else "unknown",
                )

        roblox_templates = await self.pool.fetch(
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
                datetime.datetime.now(datetime.timezone.utc),
            )
            self.logger.info(f'Cached Roblox template for asset {row["asset_id"]}')

        consent_rows = await self.pool.fetch(
            "SELECT user_id FROM mudae_dm_consent WHERE consented = TRUE"
        )
        for row in consent_rows:
            cached_mudae_consent.add(row["user_id"])
        self.logger.info(f"Cached {len(cached_mudae_consent)} Mudae DM consent(s)")

        honeypot_rows = await self.pool.fetch(
            "SELECT guild_id, channel_id FROM honeypot_channels"
        )
        for row in honeypot_rows:
            cached_honeypots.setdefault(row["guild_id"], set()).add(row["channel_id"])
        self.logger.info(f"Cached {len(honeypot_rows)} honeypot channel(s)")

        banned_rows = await self.pool.fetch("SELECT ip FROM banned_ips")
        for row in banned_rows:
            cached_banned_ips.add(row["ip"])
        self.logger.info(f"Cached {len(cached_banned_ips)} banned IP(s)")
        # No await while publishing: readers see either complete snapshot.
        self.db_cache.__dict__.update(cache.__dict__)
        self.cached_roblox_templates = cached_roblox_templates
        self.cached_mudae_consent = cached_mudae_consent
        self.cached_honeypots = cached_honeypots
        self.cached_banned_ips = cached_banned_ips

    async def add_reactions(
        self,
        message: discord.Message,
        reactions: List[EmojiInputType | discord.Reaction],
    ):
        for reaction in reactions:
            try:
                await message.add_reaction(reaction)
            except (discord.HTTPException, TypeError, ValueError) as exc:
                self.logger.debug(
                    "Failed to add reaction %r to message %s",
                    reaction,
                    message.id,
                    exc_info=exc,
                )

    @property
    def bot_permissions(self) -> discord.Permissions:
        perms = discord.Permissions()
        perms.send_messages = True
        perms.add_reactions = True
        perms.manage_emojis_and_stickers = True
        perms.embed_links = True
        perms.attach_files = True
        perms.external_emojis = True
        perms.external_stickers = True
        perms.read_message_history = True

        return perms

    def get_cog(self, name: str) -> Optional[Cog]:
        return super().get_cog(name)  # type: ignore

    @property
    def cogs(self) -> Mapping[str, Cog]:
        return super().cogs  # type: ignore

    @property
    def tools(self) -> Optional[Tools]:
        return self.get_cog("Tools")  # type: ignore

    @property
    def events(self) -> Optional[Events]:
        return self.get_cog("Events")  # type: ignore

    @property
    def logging(self) -> Optional[Logging]:
        return self.get_cog("Logging")  # type: ignore

    @property
    def settings(self) -> Optional[Settings]:
        return self.get_cog("Settings")  # type: ignore

    @property
    def discord(self) -> Optional[DiscordCog]:
        return self.get_cog("Discord")  # type: ignore

    @property
    def mudae(self) -> Optional[Mudae]:
        return self.get_cog("Mudae")  # type: ignore

    @property
    def moderation(self) -> Optional[Moderation]:
        return self.get_cog("Moderation")  # type: ignore

    @property
    def lastfm(self) -> Optional[Lastfm]:
        return self.get_cog("Lastfm")  # type: ignore

    # @property
    # def fishing(self) -> Optional[Fishing]:
    #     return self.get_cog("Fishing")  # type: ignore

    @property
    def embedcolor(self) -> int:
        return 0xFAA0C1

    async def lfm_get(self, data: Dict[Any, Any]) -> dict[str, Any]:
        return await self.lastfm_reads.get(data)
