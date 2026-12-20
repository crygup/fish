"""Helpers for sending tracked images through the configured webhooks."""

from __future__ import annotations

import random
from io import BytesIO
from typing import TYPE_CHECKING

import aiohttp
import discord
from cachetools import TTLCache

if TYPE_CHECKING:
    from core import Fishie


# Deleted webhook URLs cannot recover. Replacement URLs are immediately usable;
# temporary failures are only skipped for a minute.
_retired: set[str] = set()
_cooldown = TTLCache[str, bool](maxsize=256, ttl=60)


def _image_webhook_urls(bot: Fishie) -> tuple[str, ...]:
    """Return the configured image webhooks without duplicate/blank entries."""

    configured = bot.config.get("webhooks", {}).get("images", ())
    return tuple(
        dict.fromkeys(str(url).strip() for url in configured if str(url).strip())
    )


async def send_tracked_image(
    bot: Fishie,
    content: str,
    image: BytesIO,
    filename: str,
) -> discord.Message | None:
    """Send an image, rotating past deleted image webhooks when necessary.

    Image-history webhooks are a shared static pool.  A deleted webhook should
    not make an avatar or icon update fail, so each configured URL is tried at
    most once in a randomized order.  A fresh ``BytesIO`` is used for every
    attempt because Discord consumes the file object during upload.
    """

    urls = _image_webhook_urls(bot)
    _retired.intersection_update(urls)
    payload = image.getvalue()
    candidates = list(enumerate(urls, start=1))
    random.shuffle(candidates)
    for index, url in candidates:
        if url in _retired or url in _cooldown:
            continue
        try:
            webhook = discord.Webhook.from_url(url, session=bot.session)
        except ValueError:
            _retired.add(url)
            bot.logger.warning("Image webhook %d/%d is invalid", index, len(urls))
            continue
        try:
            return await webhook.send(
                content,
                file=discord.File(BytesIO(payload), filename=filename),
                wait=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except (discord.HTTPException, aiohttp.ClientError, TimeoutError) as error:
            if url in _retired or url in _cooldown:
                continue
            if isinstance(error, discord.HTTPException):
                if error.code == 10015:
                    _retired.add(url)
                    bot.logger.warning(
                        "Image webhook %d/%d was deleted", index, len(urls)
                    )
                    continue
                if error.status in (400, 413):
                    # A different endpoint will not fix an invalid payload.
                    raise
            _cooldown[url] = True
            bot.logger.warning(
                "Image webhook %d/%d temporarily unavailable", index, len(urls)
            )

    return None


__all__ = ["send_tracked_image"]
