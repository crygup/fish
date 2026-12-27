"""Sync built-in catalog rows without modifying user ownership or wallets."""

import asyncio
from typing import Any

import discord

from utils.racing_emoji import RACING_EMOJI_CATEGORY_NAMES, RACING_EMOJI_PRICES
from utils.shop_catalog import SHOP_CATALOG, load_shop_catalog


async def sync_shop_catalog(
    connection: Any, *, document: dict[str, Any] | None = None
) -> None:
    # A transaction also prevents a partial catalog update if validation/SQL fails.
    if document is None:
        document = load_shop_catalog()
    async with connection.transaction():
        for table, column, keys in (
            (
                "title_catalog",
                "title_key",
                [item["key"] for item in document["titles"]],
            ),
            (
                "badge_catalog",
                "badge_key",
                [
                    f"{category}:{item['key']}"
                    for section, category in (
                        ("badges", "purchase"),
                        ("stat_badges", "stat"),
                    )
                    for item in document[section]
                ],
            ),
            (
                "color_catalog",
                "color_key",
                [item["key"] for item in document["colors"]],
            ),
            ("ring_catalog", "ring_key", [item["key"] for item in document["rings"]]),
        ):
            await connection.execute(
                f"UPDATE {table} SET enabled = false WHERE catalog_managed AND NOT ({column} = ANY($1::text[]))",
                keys,
            )
        for item in document["titles"]:
            await connection.execute(
                """INSERT INTO title_catalog(title_key, display_name, price, category, enabled, catalog_managed)
                VALUES ($1, $2, $3, $4, $5, true)
                ON CONFLICT (title_key) DO UPDATE SET display_name = EXCLUDED.display_name,
                    price = EXCLUDED.price, category = EXCLUDED.category,
                    enabled = EXCLUDED.enabled, catalog_managed = true""",
                item["key"],
                item["description"],
                item["price"],
                item.get("category", "Misc titles"),
                item.get("enabled", True),
            )
        for section, category in (("badges", "purchase"), ("stat_badges", "stat")):
            for item in document[section]:
                custom = item.get("kind") == "custom_emoji"
                emoji = discord.PartialEmoji.from_str(item.get("emoji", ""))
                await connection.execute(
                    """INSERT INTO badge_catalog(badge_key, category, display_name,
                        emoji_name, emoji_id, is_custom, unicode, animated, price, enabled, catalog_managed)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, true)
                    ON CONFLICT (badge_key) DO UPDATE SET category = EXCLUDED.category,
                        display_name = EXCLUDED.display_name, emoji_name = EXCLUDED.emoji_name,
                        emoji_id = EXCLUDED.emoji_id, is_custom = EXCLUDED.is_custom,
                        unicode = EXCLUDED.unicode, animated = EXCLUDED.animated,
                        price = EXCLUDED.price, enabled = EXCLUDED.enabled, catalog_managed = true""",
                    f"{category}:{item['key']}",
                    category,
                    item["description"],
                    "" if custom else emoji.name,
                    None if custom else emoji.id,
                    custom or emoji.id is not None,
                    not custom and emoji.id is None,
                    emoji.animated,
                    item.get("price"),
                    item.get("enabled", True),
                )
        for item in document["colors"]:
            await connection.execute(
                """INSERT INTO color_catalog(color_key, display_name, hex_value, price, enabled, catalog_managed)
                VALUES ($1, $2, $3, $4, $5, true)
                ON CONFLICT (color_key) DO UPDATE SET display_name = EXCLUDED.display_name,
                    hex_value = EXCLUDED.hex_value, price = EXCLUDED.price,
                    enabled = EXCLUDED.enabled, catalog_managed = true""",
                item["key"],
                item["description"],
                item.get("hex_value") or "#000000",
                item["price"],
                item.get("enabled", True),
            )
        for item in document["rings"]:
            emoji = discord.PartialEmoji.from_str(item["emoji"])
            await connection.execute(
                """INSERT INTO ring_catalog(ring_key, display_name, emoji_name, emoji_id,
                    unicode, animated, display, price, enabled, catalog_managed)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, true)
                ON CONFLICT (ring_key) DO UPDATE SET display_name = EXCLUDED.display_name,
                    emoji_name = EXCLUDED.emoji_name, emoji_id = EXCLUDED.emoji_id,
                    unicode = EXCLUDED.unicode, animated = EXCLUDED.animated,
                    display = EXCLUDED.display, price = EXCLUDED.price,
                    enabled = EXCLUDED.enabled, catalog_managed = true""",
                item["key"],
                item["name"],
                emoji.name,
                emoji.id,
                emoji.id is None,
                emoji.animated,
                item["emoji"],
                item["price"],
                item.get("enabled", True),
            )


async def refresh_shop(bot: Any) -> str:
    from core.reload.live_code import InvalidChange, UnsafeChange
    from extensions import currency

    from . import badges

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
