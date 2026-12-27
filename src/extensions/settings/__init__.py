from __future__ import annotations

import secrets
import time
from functools import partial
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import discord
from discord import app_commands
from discord.ext import commands

from utils import AuthorLayoutView, emojis
from utils.converters import normalize_letterboxd

from .logging import Logging
from .notify_commands import Notify
from .server import Server

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


LASTFM_CALLBACK_URL = "https://crygup.com/fishie"
LASTFM_STATE_TTL = 10 * 60
STEAM_CALLBACK_URL = "https://crygup.com/fishie"
STEAM_STATE_TTL = 10 * 60
ANILIST_CALLBACK_URL = "https://crygup.com/fishie"
ANILIST_STATE_TTL = 10 * 60


def _discord_state(
    bot: Fishie,
    store: str,
    ttl: int,
    user_id: int,
    channel_id: int | None,
    message_id: int | None,
    *,
    token_bytes: int = 24,
    id_type: type[int] | type[str] = int,
) -> str:
    now = int(time.time())
    states = getattr(bot, store, None)
    if states is None:
        states = {}
        setattr(bot, store, states)
    for token, state_data in list(states.items()):
        if int(state_data.get("expires", 0)) < now:
            states.pop(token, None)
    token = secrets.token_urlsafe(token_bytes)
    state_data: dict[str, int | str] = {
        "user_id": int(user_id),
        "source": "discord",
        "expires": now + ttl,
    }
    if channel_id is not None and message_id is not None:
        state_data["channel_id"] = id_type(channel_id)
        state_data["message_id"] = id_type(message_id)
    states[token] = state_data
    return token


def _lastfm_authorization_url(
    bot: Fishie,
    user_id: int,
    *,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> str:
    token = _discord_state(
        bot, "_lastfm_oauth_states", LASTFM_STATE_TTL,
        user_id, channel_id, message_id,
        token_bytes=32, id_type=str,
    )
    state = f"lastfm_{token}"
    callback = f"{LASTFM_CALLBACK_URL}?{urlencode({'lastfm_state': state})}"
    return "https://www.last.fm/api/auth/?" + urlencode(
        {"api_key": bot.config["keys"]["lastfm_cb"], "cb": callback}
    )


def _steam_authorization_url(
    bot: Fishie,
    user_id: int,
    *,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> str:
    token = _discord_state(
        bot, "_steam_oauth_states", STEAM_STATE_TTL,
        user_id, channel_id, message_id,
    )
    callback = f"{STEAM_CALLBACK_URL}?{urlencode({'steam_state': token})}"
    return "https://steamcommunity.com/openid/login?" + urlencode(
        {
            "openid.ns": "http://specs.openid.net/auth/2.0",
            "openid.mode": "checkid_setup",
            "openid.return_to": callback,
            "openid.realm": "https://crygup.com/",
            "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
            "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
        }
    )


def _anilist_authorization_url(
    bot: Fishie,
    user_id: int,
    *,
    channel_id: int | None = None,
    message_id: int | None = None,
) -> str:
    token = _discord_state(
        bot, "_anilist_oauth_states", ANILIST_STATE_TTL,
        user_id, channel_id, message_id,
    )
    return "https://anilist.co/api/v2/oauth/authorize?" + urlencode(
        {
            "client_id": bot.config["keys"]["anilist_id"],
            "redirect_uri": ANILIST_CALLBACK_URL,
            "response_type": "code",
            "state": f"anilist_{token}",
        }
    )


async def _disconnect_lastfm(bot: Fishie, user_id: int) -> None:
    await bot.pool.execute(
        "UPDATE accounts SET lastfm = NULL, lastfm_session_key = NULL WHERE user_id = $1",
        user_id,
    )
    await bot.refresh_account_cache(user_id)


async def _disconnect_steam(bot: Fishie, user_id: int) -> None:
    await bot.pool.execute(
        "UPDATE accounts SET steam = NULL WHERE user_id = $1",
        user_id,
    )


async def _disconnect_anilist(bot: Fishie, user_id: int) -> None:
    await bot.pool.execute(
        "UPDATE accounts SET anilist = NULL, anilist_access_token = NULL "
        "WHERE user_id = $1",
        user_id,
    )
    await bot.refresh_account_cache(user_id)


_OAUTH_SERVICES = {
    "lastfm": (
        "Last.fm",
        emojis.lfm_emoji,
        _lastfm_authorization_url,
        _disconnect_lastfm,
    ),
    "steam": ("Steam", emojis.steam, _steam_authorization_url, _disconnect_steam),
    "anilist": (
        "AniList",
        emojis.anilist,
        _anilist_authorization_url,
        _disconnect_anilist,
    ),
}
_PROFILE_SERVICES = {
    "letterboxd": (
        "Letterboxd",
        emojis.letterboxd,
        "Username, profile URL, or boxd.it link",
    ),
    "roblox": ("Roblox", emojis.roblox, "Username"),
}


class Settings(Logging, Server, Notify):
    """User and server settings"""

    emoji = discord.PartialEmoji(name="\U00002699\U0000fe0f")

    def __init__(self, bot: Fishie):
        super().__init__()
        self.bot = bot

    @commands.command(name="accounts")
    async def accounts(self, ctx: Context):
        """Link or manage your Letterboxd, Roblox, Last.fm, Steam and AniList accounts."""
        await send_accounts(ctx)


async def send_accounts(ctx: Context) -> None:
    await ctx.send(
        view=await ManageAccountsView.load(ctx),
        allowed_mentions=discord.AllowedMentions.none(),
        ephemeral=ctx.interaction is not None,
    )


class ManageAccountsView(AuthorLayoutView):
    def __init__(self, ctx: Context, row):
        super().__init__(ctx, timeout=120)
        oauth = discord.ui.ActionRow()
        profiles = discord.ui.ActionRow()
        for key, (name, emoji, _, _) in _OAUTH_SERVICES.items():
            linked = bool(row and row[key])
            button = discord.ui.Button(
                label=f"Unlink {name}" if linked else f"Link {name}",
                emoji=emoji,
                style=discord.ButtonStyle.danger
                if linked
                else discord.ButtonStyle.success,
            )
            button.callback = partial(self._oauth, key, linked)
            oauth.add_item(button)

        for key, (name, emoji, _) in _PROFILE_SERVICES.items():
            linked = bool(row and row[key])
            button = discord.ui.Button(
                label=f"Edit {name}" if linked else f"Link {name}",
                emoji=emoji,
                style=discord.ButtonStyle.primary
                if linked
                else discord.ButtonStyle.success,
            )
            button.callback = partial(self._profile, key)
            profiles.add_item(button)

        self.add_item(
            discord.ui.Container(oauth, profiles, accent_color=ctx.bot.embedcolor)
        )

    @classmethod
    async def load(cls, ctx: Context) -> ManageAccountsView:
        row = await ctx.bot.pool.fetchrow(
            "SELECT lastfm, steam, roblox, letterboxd, anilist FROM accounts "
            "WHERE user_id = $1",
            ctx.author.id,
        )
        return cls(ctx, row)

    async def _oauth(
        self, key: str, linked: bool, interaction: discord.Interaction
    ) -> None:
        name, emoji, authorize, disconnect = _OAUTH_SERVICES[key]
        if linked:
            await disconnect(self.ctx.bot, interaction.user.id)
            await interaction.response.edit_message(
                view=await self.load(self.ctx),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await interaction.followup.send(
                f"{name} disconnected.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        message = interaction.message
        public = message if message and not message.flags.ephemeral else None
        url = authorize(
            self.ctx.bot,
            interaction.user.id,
            channel_id=public.channel.id if public else None,
            message_id=public.id if public else None,
        )
        view = discord.ui.View(timeout=600)
        view.add_item(
            discord.ui.Button(label=f"Authorize on {name}", emoji=emoji, url=url)
        )
        await interaction.response.send_message(
            view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )

    async def _profile(self, key: str, interaction: discord.Interaction) -> None:
        current = await self.ctx.bot.pool.fetchval(
            f'SELECT "{key}" FROM accounts WHERE user_id = $1', interaction.user.id
        )
        await interaction.response.send_modal(AccountModal(self, key, current))


class AccountModal(discord.ui.Modal):
    def __init__(self, panel: ManageAccountsView, key: str, current: str | None):
        name, _, placeholder = _PROFILE_SERVICES[key]
        super().__init__(
            title=f"Edit {name}" if current else f"Link {name}", timeout=300
        )
        self.panel = panel
        self.key = key
        self.current = current
        self.username = discord.ui.TextInput(
            default=current,
            placeholder=placeholder,
            required=not current,
            max_length=100,
        )
        self.add_item(
            discord.ui.Label(
                text=name,
                description="Clear to unlink." if current else None,
                component=self.username,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.panel.interaction_check(interaction):
            return
        # A boxd.it profile may need several redirects before we can save it.
        await interaction.response.defer()
        ctx = self.panel.ctx
        value = self.username.value.strip() or None
        if value and self.key == "letterboxd":
            try:
                value = await normalize_letterboxd(ctx, value)
            except commands.BadArgument as error:
                await interaction.followup.send(
                    str(error),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return

        name = _PROFILE_SERVICES[self.key][0]
        notice = "No changes made."
        if value != self.current:
            await ctx.bot.pool.execute(
                f'INSERT INTO accounts (user_id, "{self.key}") VALUES ($1, $2) '
                f'ON CONFLICT (user_id) DO UPDATE SET "{self.key}" = $2',
                interaction.user.id,
                value,
            )
            notice = f"{name} linked: {value}" if value else f"{name} disconnected."
        await interaction.edit_original_response(
            view=await ManageAccountsView.load(ctx),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await interaction.followup.send(
            notice, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
        )


async def setup(bot: Fishie):
    await bot.add_cog(Settings(bot))
