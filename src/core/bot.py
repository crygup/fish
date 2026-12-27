from __future__ import annotations

import asyncio
import datetime
import os
import pkgutil
import sys
from collections.abc import Mapping
from logging import Logger
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    TypeVar,
    cast,
)

import aiohttp
import asyncpg
import discord
from discord import app_commands
from discord.abc import Messageable
from discord.ext import commands

from core.reload.reloading import ReloadManager
from services.economy.badges import BadgeService, reconcile_stat_badges
from services.economy.currency import CurrencyService
from services.lastfm import LastFmReads
from services.presence import StatusRotation
from utils import (
    MESSAGE_RE,
    Config,
    DownloadPool,
    EmojiInputType,
    Emojis,
    update_pokemon,
)
from utils.credentials import encrypt_logger_credentials
from utils.error_reports import send_report

from .app_layout import build_layout, describe_missing_app_parameters
from .cache import db_cache, populate_cache
from .cog import command_paths, invoked_command
from .command_limits import (
    disable_exemption,
    install_command_limits,
    restriction_target,
)
from .database import check_database
from .operations import Draining, Operations
from .responses import ResponseRegistry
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


if TYPE_CHECKING:
    from extensions.context import Context
    from extensions.discord_ext import Discord as DiscordCog
    from extensions.events import Events
    from extensions.logging import Logging
    from extensions.settings import Settings
    from extensions.tools import Tools

    from .cog import Cog

FCT = TypeVar("FCT", bound="Context")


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


async def get_prefix(bot: Fishie, message: discord.Message) -> list[str]:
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
        if self._declared_commands is None:
            self._declared_commands = self._global_commands
            self._global_commands = build_layout(self._declared_commands)

    async def _call(self, interaction: discord.Interaction[Any]) -> None:
        # Both hybrid and pure app commands bypass Bot.invoke, as do context menus.
        ops: Operations = self.client.operations
        if not ops.accepting:
            target = getattr(interaction.command, "wrapped", interaction.command)
            if getattr(target, "extras", {}).get("during_drain"):
                await super()._call(interaction)
            elif interaction.type == discord.InteractionType.autocomplete:
                await interaction.response.autocomplete([])
            else:
                await interaction.response.send_message(str(Draining()), ephemeral=True)
            return
        with ops.track("commands"):
            await super()._call(interaction)

    async def interaction_check(self, interaction: discord.Interaction[Any]) -> bool:
        return await self.client._check_app_command_disabled(interaction)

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
            content = f"Try again {discord.utils.format_dt(expires_at, 'R')}."
            send = (
                interaction.followup.send
                if interaction.response.is_done()
                else interaction.response.send_message
            )
            await send(content, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        await super().on_error(interaction, error)


class Fishie(commands.Bot):
    custom_emojis = Emojis()
    _steam_oauth_states: dict[str, dict[str, int | str]]
    _spotify_oauth_states: dict[str, dict[str, int | str]]
    _anilist_oauth_states: dict[str, dict[str, int | str]]
    _lastfm_oauth_states: dict[str, dict[str, int | str]]
    pokemon: list[str]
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
        self.testing: bool = self.instance == "testing"
        self.db_cache = db_cache()
        self.command_vips: set[int] = set()
        self.currency = CurrencyService(pool)
        self.badges = BadgeService(pool)
        self.logger: Logger = logger
        self.pool = pool
        self.session = session
        self.start_time: datetime.datetime
        self.context_cls: type[commands.Context[Fishie]] = commands.Context
        extension_root = Path(__file__).resolve().parents[1] / "extensions"
        self._extensions = [
            module.name
            for module in pkgutil.iter_modules(
                [str(extension_root)], prefix="extensions."
            )
        ]
        self.spotify_key: str | None = None
        self.cached_covers: dict[str, tuple[str, bool]] = {}
        self.cached_roblox_templates: dict[
            int, tuple[str, dict, datetime.datetime]
        ] = {}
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
        self.status_rotation = StatusRotation(self)
        self._restart_message_checked = False
        self.error_logs = None
        self.responses = ResponseRegistry()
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

        if self.is_new_bot:
            return self.new_bot_id
        if self.is_testing_bot:
            configured = self.config.get("ids", {}).get("testing_bot_id")
            if configured:
                return int(configured)
        return self.legacy_bot_id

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
        return int(super().application_id or self.active_bot_id)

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
        return disable_exemption(command) in {"server", "global"}

    @staticmethod
    def _global_disable_excluded(command: Any) -> bool:
        return disable_exemption(command) == "global"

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
                if wrapped := getattr(app, "wrapped", None):
                    return wrapped
                # A standalone slash command can share a name with a native
                # text group. Only pair them when the group declares this path.
                text = self.get_command(path)
                if text is not None and text.extras.get("slash_path") == path:
                    return text
                return None
        return None

    def _globally_disabled_target(self, command: Any) -> str | None:
        """Return the global restriction matching *command*, if any."""

        if self._global_disable_excluded(command):
            return None

        for target in command_paths(command):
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
            message = "You are blocked from using Fishie commands."
        elif (target := self._globally_disabled_target(command)) is not None:
            message = f"The `{target}` command is disabled globally."
        else:
            return True
        if (
            interaction.type != discord.InteractionType.autocomplete
            and not interaction.response.is_done()
        ):
            await interaction.response.send_message(
                message,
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

        target = restriction_target(ctx)
        globally_disabled = self._globally_disabled_target(target)
        if globally_disabled is not None:
            raise commands.CheckFailure(
                f"The `{globally_disabled}` command is disabled globally."
            )

        if ctx.guild is None:
            return True
        if self._command_disable_excluded(ctx.command):
            return True

        channel_id = getattr(ctx.channel, "id", 0)
        disabled = self.db_cache.disabled_commands
        for name in command_paths(target):
            if any(
                (ctx.guild.id, name, scope) in disabled for scope in (channel_id, 0)
            ):
                raise commands.CheckFailure(
                    f"The `{name}` command is disabled in this channel."
                )
        return True

    prepare_app_command = staticmethod(describe_missing_app_parameters)

    async def invoke(self, ctx: commands.Context[Fishie]) -> None:
        if ctx.command is None:
            await super().invoke(ctx)
            return
        if hasattr(ctx, "_responses"):
            self.responses.begin(ctx)
        target = invoked_command(ctx)
        policy = target.extras if target else {}
        # A restart must not wait on itself. This still runs normal owner checks.
        if policy.get("lifecycle"):
            await super().invoke(ctx)
        elif not self.operations.accepting:
            if policy.get("during_drain"):
                await super().invoke(ctx)
            else:
                await ctx.send(str(Draining()))
        else:
            with self.operations.track("commands"):
                await super().invoke(ctx)

    async def on_raw_message_edit(self, event: discord.RawMessageUpdateEvent) -> None:
        await self.responses.edit(self, event)

    async def on_raw_message_delete(
        self, payload: discord.RawMessageDeleteEvent
    ) -> None:
        await self.responses.remove(payload.channel_id, {payload.message_id})

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        await self.responses.remove(payload.channel_id, payload.message_ids)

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

    async def log_error(
        self,
        error: BaseException,
        *,
        context: Any | None = None,
        interaction: discord.Interaction | None = None,
        event: str | None = None,
        event_args: tuple[Any, ...] = (),
    ) -> None:
        await send_report(
            self,
            error,
            context=context,
            interaction=interaction,
            event=event,
            event_args=event_args,
        )

    async def on_error(self, event: str, *args: Any, **kwargs: Any) -> None:
        _, error, _ = sys.exc_info()
        if not error:
            raise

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

    def apply_command_checks(self) -> None:
        for command in self.walk_commands():
            install_command_limits(command)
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
            self.command_vips = {
                row["user_id"]
                for row in await connection.fetch("SELECT user_id FROM command_vips")
            }
            await encrypt_logger_credentials(connection)

        self.activity = await self.status_rotation.next_activity()

        self.error_logs = discord.Webhook.from_url(
            self.config["webhooks"]["error_logs"], session=self.session
        )

        await self.load_extensions()
        self.apply_command_checks()
        if not self.is_legacy_bot:
            try:
                await reconcile_stat_badges(self.pool, bot_id=self.active_bot_id)
            except Exception:
                # A missing/partially migrated badge schema must not prevent the
                # bot from starting. The next stats refresh retries reconciliation.
                self.logger.exception("Could not reconcile stat badges at startup")
        from services.privacy.deletions import privacy_listener

        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._privacy_listener_task = asyncio.create_task(
            privacy_listener(self, ready), name="privacy-listener"
        )
        await ready
        await update_pokemon(self)
        self.logger.info(f"Added {len(self.pokemon):,} pokemon")
        from .app_sync import sync_if_changed
        from .control import Control

        await sync_if_changed(self)
        self._control = Control(self.instance, self.reload_manager.execute)
        await self._control.start()

    async def on_ready(self) -> None:
        self.status_rotation.start()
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
        self, *, message: str | int, channel: Messageable | None = None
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
        cls: type[FCT] | None = None,
    ) -> Context | commands.Context[Fishie]:
        return await super().get_context(message, cls=cls or self.context_cls)

    async def close(self) -> None:
        if self._control is not None:
            await self._control.close()
        await self.reload_manager.close()
        await self.status_rotation.close()
        if self._resources_closed:
            await super().close()
            return
        self._resources_closed = True
        privacy_task = getattr(self, "_privacy_listener_task", None)
        if privacy_task is not None:
            privacy_task.cancel()
            await asyncio.gather(privacy_task, return_exceptions=True)
        self.logger.info("Logging out")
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

    async def populate_cache(self) -> None:
        await populate_cache(self)

    async def add_reactions(
        self,
        message: discord.Message,
        reactions: list[EmojiInputType | discord.Reaction],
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

    def get_cog(self, name: str) -> Cog | None:
        return super().get_cog(name)  # type: ignore

    @property
    def cogs(self) -> Mapping[str, Cog]:
        return super().cogs  # type: ignore

    @property
    def tools(self) -> Tools | None:
        return self.get_cog("Tools")  # type: ignore

    @property
    def events(self) -> Events | None:
        return self.get_cog("Events")  # type: ignore

    @property
    def logging(self) -> Logging | None:
        return self.get_cog("Logging")  # type: ignore

    @property
    def settings(self) -> Settings | None:
        return self.get_cog("Settings")  # type: ignore

    @property
    def discord(self) -> DiscordCog | None:
        return self.get_cog("Discord")  # type: ignore

    @property
    def embedcolor(self) -> int:
        return 0xFAA0C1

    async def lfm_get(self, data: dict[Any, Any]) -> dict[str, Any]:
        return await self.lastfm_reads.get(data)
