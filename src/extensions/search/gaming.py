from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import quote, unquote

import discord
from cachetools import TTLCache
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils.discovery import Results, label, lookup
from utils.emojis import steam as steam_emoji
from utils.paginator import LayoutPager

from .patches import show_patches

if TYPE_CHECKING:
    from extensions.context import Context
    from extensions.events import Events

_STEAM = "1"
_DEALS_PER_PAGE = 7
_DEALS = TTLCache[tuple[str, str], list[dict[str, Any]]](maxsize=100, ttl=600)
_STORES = TTLCache[str, dict[str, str]](maxsize=1, ttl=86400)
_TIMES = TTLCache[str, tuple[str, list[str]]](maxsize=300, ttl=86400)


async def _store_names(ctx: Context) -> dict[str, str]:
    if names := _STORES.get("names"):
        return names
    stores = await lookup(
        ctx.session, "CheapShark", "https://www.cheapshark.com/api/1.0/stores"
    )
    names = {
        str(s["storeID"]): s["storeName"]
        for s in stores
        if s.get("isActive") in (1, "1")
    }
    if not names:
        raise commands.BadArgument("CheapShark couldn't load the store list right now.")
    _STORES["names"] = names
    return names


async def _discounts(ctx: Context, title: str, store_ids: str) -> list[dict[str, Any]]:
    key = title.casefold(), store_ids
    if key not in _DEALS:
        params: dict[str, str | int] = {"pageSize": 60, "onSale": 1}
        if title:
            params["title"] = title
        if store_ids:
            params["storeID"] = store_ids
        data = await lookup(
            ctx.session,
            "CheapShark",
            "https://www.cheapshark.com/api/1.0/deals",
            params=params,
        )
        if not isinstance(data, list):
            raise commands.BadArgument("CheapShark couldn't find deals right now.")
        _DEALS[key] = data
    return _DEALS[key]


async def _store_deals(
    ctx: Context, title: str, selected: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    deals = await _discounts(ctx, title, ",".join(selected))
    if selected and (_STEAM not in selected or len(selected) == 1):
        return deals
    # CheapShark's first 60 cross-store deals can omit Steam altogether.
    steam = [d for d in deals if str(d["storeID"]) == _STEAM]
    if not steam:
        try:
            steam = await _discounts(ctx, title, _STEAM)
        except commands.BadArgument:
            if not deals:
                raise
            return deals
    mixed = [d for d in deals if str(d["storeID"]) != _STEAM]
    for i, deal in enumerate(steam):
        mixed.insert(i * _DEALS_PER_PAGE, deal)
    return mixed[:60]


def _deal_results(
    title: str, stores: dict[str, str], deals: list[dict[str, Any]]
) -> Results:
    rows = []
    for deal in deals:
        if not deal.get("dealID") or str(deal.get("isOnSale")) != "1":
            continue
        store = label(stores.get(str(deal["storeID"]), "Store"), 40)
        url = "https://www.cheapshark.com/redirect?dealID=" + quote(
            unquote(deal["dealID"]), safe=""
        )
        rows.append(
            f"[{label(deal['title'],72)}]({url}) · **${deal['salePrice']}** ~~${deal['normalPrice']}~~ · {float(deal['savings']):.0f}% off · {store}"
        )

    heading = f"PC game deals for {label(title)}" if title else "PC game deals"
    return Results(
        heading,
        rows,
        per_page=_DEALS_PER_PAGE,
        footer="USD · CheapShark",
        details=(
            ""
            if rows
            else "No active deals found. Try another store or a shorter game title."
        ),
    )


class StoreSelect(discord.ui.Select["DealsPager"]):
    async def callback(self, interaction: discord.Interaction) -> None:
        pager = self.view
        if not pager:
            return
        selected = (
            ()
            if "all" in self.values
            else tuple(sid for sid in pager.stores if sid in self.values)
        )
        pager.requested = selected
        await interaction.response.defer()
        try:
            deals = await _store_deals(pager.ctx, pager.title, selected)
        except commands.BadArgument as error:
            await interaction.followup.send(str(error), ephemeral=True)
            return
        if pager.requested != selected or pager.is_finished():
            return
        pager.selected = selected
        pager.source = _deal_results(pager.title, pager.stores, deals)
        await pager._set_layout_page(interaction, 0)


class DealsPager(LayoutPager):
    def __init__(
        self, ctx: Context, title: str, stores: dict[str, str], results: Results
    ):
        self.title = title
        self.stores = stores
        self.selected: tuple[str, ...] = ()
        self.requested: tuple[str, ...] = ()
        super().__init__(results, ctx=ctx)

    def _page_items(self) -> list[discord.ui.Item[Any]]:
        items = super()._page_items()
        options = [discord.SelectOption(label="All stores", value="all")]
        options.extend(
            discord.SelectOption(
                label=name[:100],
                value=sid,
                default=sid in self.selected,
                emoji=steam_emoji if sid == _STEAM else None,
            )
            for sid, name in list(self.stores.items())[:24]
        )
        self.store_select = StoreSelect(
            placeholder="All stores",
            min_values=0,
            max_values=len(options),
            options=options,
        )
        items.append(discord.ui.ActionRow(self.store_select))
        return items

    async def on_timeout(self) -> None:
        self.store_select.disabled = True
        await super().on_timeout()


class GameDiscovery(Cog):
    @commands.hybrid_group(name="overwatch", aliases=("ow", "ow2"))
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def overwatch(self, ctx: Context) -> None:
        """Browse Overwatch patch notes."""
        await show_patches(ctx, "Overwatch")

    @overwatch.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def overwatch_patch(self, ctx: Context) -> None:
        """Browse Overwatch patch notes."""
        await show_patches(ctx, "Overwatch")

    @commands.hybrid_group(name="deadlock")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def deadlock(self, ctx: Context) -> None:
        """Browse Deadlock patch notes."""
        await show_patches(ctx, "Deadlock")

    @deadlock.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def deadlock_patch(self, ctx: Context) -> None:
        """Browse Deadlock patch notes."""
        await show_patches(ctx, "Deadlock")

    @commands.hybrid_group(name="valorant", aliases=("val",))
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def valorant(self, ctx: Context) -> None:
        """Browse Valorant patch notes."""
        await show_patches(ctx, "Valorant")

    @valorant.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def valorant_patch(self, ctx: Context) -> None:
        """Browse Valorant patch notes."""
        await show_patches(ctx, "Valorant")

    @commands.hybrid_group(
        name="counterstrike", aliases=("cs", "cs2", "csgo", "counter-strike")
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def counterstrike(self, ctx: Context) -> None:
        """Browse Counter-Strike patch notes."""
        await show_patches(ctx, "Counter-Strike")

    @counterstrike.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def counterstrike_patch(self, ctx: Context) -> None:
        """Browse Counter-Strike patch notes."""
        await show_patches(ctx, "Counter-Strike")

    @commands.hybrid_group(
        name="isaac", aliases=("tboi", "boi", "bindingofisaac", "thebindingofisaac")
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def isaac(self, ctx: Context) -> None:
        """Browse The Binding of Isaac patch notes."""
        await show_patches(ctx, "The Binding of Isaac")

    @isaac.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def isaac_patch(self, ctx: Context) -> None:
        """Browse The Binding of Isaac patch notes."""
        await show_patches(ctx, "The Binding of Isaac")

    @commands.hybrid_group(name="riskofrain2", aliases=("ror2", "ror", "riskofrain"))
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def riskofrain2(self, ctx: Context) -> None:
        """Browse Risk of Rain 2 patch notes."""
        await show_patches(ctx, "Risk of Rain 2")

    @riskofrain2.command(name="patch", aliases=("patches", "patchnotes", "updates"))
    async def riskofrain2_patch(self, ctx: Context) -> None:
        """Browse Risk of Rain 2 patch notes."""
        await show_patches(ctx, "Risk of Rain 2")

    @commands.command(name="deals")
    @commands.cooldown(1, 4, commands.BucketType.user)
    async def deals(
        self,
        ctx: Context,
        *,
        game: str = commands.param(
            default="", description="Game title. Leave blank for current PC deals."
        ),
    ) -> None:
        """Browse PC game discounts across stores or search by title."""
        async with ctx.typing():
            title = game.strip()[:120]
            stores, deals = await asyncio.gather(
                _store_names(ctx), _store_deals(ctx, title)
            )
            results = _deal_results(title, stores, deals)
            await DealsPager(ctx, title, stores, results).start()

    async def _game_times(self, ctx: Context, query: str) -> tuple[str, list[str]]:
        if hit := _TIMES.get(query.casefold()):
            return hit
        events = cast("Events | None", self.bot.get_cog("Events"))
        token = await events._get_twitch_access_token() if events else None
        if not token:
            raise commands.BadArgument(
                "Game completion times aren't available right now."
            )
        headers = {
            "Client-ID": self.bot.config["keys"]["twitch_id"],
            "Authorization": f"Bearer {token}",
        }
        games = await lookup(
            ctx.session,
            "IGDB",
            "https://api.igdb.com/v4/games",
            method="POST",
            headers=headers,
            data=f"search {json.dumps(query,ensure_ascii=False)}; fields name,slug; limit 10;",
        )
        if not games:
            raise commands.BadArgument("No game found on IGDB. Try a different title.")
        game = next(
            (x for x in games if x["name"].casefold() == query.casefold()), games[0]
        )
        times = await lookup(
            ctx.session,
            "IGDB",
            "https://api.igdb.com/v4/game_time_to_beats",
            method="POST",
            headers=headers,
            data=f"fields hastily,normally,completely; where game_id = {int(game['id'])}; limit 1;",
        )
        values = times[0] if times else {}
        rows = []
        for key, style in (
            ("hastily", "Main story"),
            ("normally", "Normal playthrough"),
            ("completely", "Completionist"),
        ):
            if seconds := values.get(key):
                hours, minutes = divmod(round(seconds / 60), 60)
                rows.append(f"**{style}** · {hours:,}h {minutes}m")
        name = label(game["name"])
        if not rows:
            raise commands.BadArgument(
                f"No completion times have been reported for **{name}** on IGDB."
            )
        item = (f"[{name}](https://www.igdb.com/games/{game['slug']})", rows)
        _TIMES[query.casefold()] = item
        return item

    @commands.command(name="howlong")
    @commands.cooldown(1, 4, commands.BucketType.user)
    async def howlong(
        self,
        ctx: Context,
        *,
        game: str = commands.param(description="Game title, for example Elden Ring"),
    ) -> None:
        """See estimated game completion times by play style."""
        query = " ".join(game.split())
        if not 1 <= len(query) <= 140:
            raise commands.BadArgument("Provide a game title up to 140 characters.")
        async with ctx.typing():
            title, rows = await self._game_times(ctx, query)
            await Results(title, rows).send(ctx)
