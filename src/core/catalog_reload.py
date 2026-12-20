"""Refresh the shop from one validated snapshot, without reloading Currency."""

import asyncio
from typing import Any

from utils.racing_emoji import RACING_EMOJI_CATEGORY_NAMES, RACING_EMOJI_PRICES
from utils.shop_catalog import SHOP_CATALOG, load_shop_catalog

from . import badges
from .catalogs import sync_shop_catalog
from .live_code import InvalidChange, UnsafeChange


async def refresh_shop(bot: Any) -> str:
    from extensions import currency

    cog = bot.get_cog("Currency")
    if not isinstance(cog, currency.Currency):
        raise UnsafeChange("The Currency cog must be running to refresh the shop.")

    try:
        document = await asyncio.to_thread(load_shop_catalog)
        seeds = currency.ShopOffers.from_document(document)
    except (OSError, KeyError, TypeError, ValueError) as error:
        raise InvalidChange("Cannot read or validate shop_catalog.json.") from error

    # These keys have corresponding logic in Python. Changing their labels and
    # prices is safe, changing their meaning requires an accompanying code update.
    stat = {row["key"]: row for row in document["stat_badges"]}
    if stat.keys() != badges.STAT_BADGE_DEFINITIONS.keys():
        raise UnsafeChange(
            "Changing stat badge keys requires code changes and a restart."
        )
    racing = document["racing_emoji"]
    if {r["key"]: r["classifier"] for r in racing} != {
        r["key"]: r["classifier"] for r in SHOP_CATALOG["racing_emoji"]
    }:
        raise UnsafeChange("Changing racing emoji classifiers requires a restart.")
    emojis = {key: row["emoji"] for key, row in stat.items()}
    prices = {r["classifier"]: r["price"] for r in racing}
    labels = {r["classifier"]: r["label"] for r in racing}
    stat_changed = stat != badges.STAT_BADGE_DEFINITIONS

    async with cog.catalog_lock:
        if cog.active_orders:
            raise InvalidChange("A shop purchase is in progress. Try again shortly.")
        async with bot.pool.acquire() as connection:
            async with connection.transaction():
                await sync_shop_catalog(connection, document=document)
                offers = await cog.read_catalog(connection, seeds)

            # No await between commit and publication. Keep the existing mappings
            # so modules that imported them directly see the new data too.
            currency._catalog = offers
            SHOP_CATALOG.clear()
            SHOP_CATALOG.update(document)
            badges.STAT_BADGE_DEFINITIONS.update(stat)
            badges.STAT_BADGE_EMOJIS.update(emojis)
            RACING_EMOJI_PRICES.update(prices)
            RACING_EMOJI_CATEGORY_NAMES.update(labels)
            if stat_changed:
                badges.schedule_stat_badge_refresh(bot, delay=0)

    return "Shop offers, racing emoji and badge definitions refreshed."
