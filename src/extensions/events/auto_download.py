from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord.ext import commands

from core import Cog, is_operational_guild
from utils import (
    KLIPY_RE,
    TENOR_PAGE_RE,
    Downloader,
    KlipyUrlConverter,
    MediaConverter,
    TenorUrlConverter,
)
from utils.media_sites import media_site

if TYPE_CHECKING:
    from extensions.context import Context


class AutoDownload(Cog):
    cd_mapping: commands.CooldownMapping[discord.Message]

    @commands.Cog.listener("on_message")
    async def auto_download(self, message: discord.Message):
        if is_operational_guild(message):
            return
        if message.channel.id not in self.bot.db_cache.auto_downloads:
            return

        if message.author.bot:
            return

        source = next(
            (url for url in MediaConverter.message_links(message) if media_site(url)),
            None,
        )
        if not source or not self.bot.operations.accepting:
            return
        with self.bot.operations.track("downloads"):
            await self._auto_download(message, source)

    async def _auto_download(self, message: discord.Message, source: str) -> None:
        # A link in a command belongs to that command, not the channel listener.
        ctx: Context = await self.bot.get_context(message)  # type: ignore
        if ctx.command is not None or any(
            handles(message)
            for cog in self.bot.cogs.values()
            if (handles := getattr(cog, "handles_download_message", None))
        ):
            return

        bucket = self.cd_mapping.get_bucket(message)

        if bucket:
            retry_after = bucket.update_rate_limit()

            if retry_after:
                return

        if TENOR_PAGE_RE.match(source):
            try:
                url = await TenorUrlConverter().convert(ctx, source)
                await Downloader(
                    ctx,
                    url,
                    hidden=True,
                    auto_download=True,
                    allow_temporary_hosting=True,
                ).send_tenor_gif(source)
                return

            except commands.BadArgument:
                pass

        if KLIPY_RE.match(source):
            try:
                url = await KlipyUrlConverter().convert(ctx, source)
                async with ctx.typing(ephemeral=True):
                    await Downloader(
                        ctx,
                        url,
                        format="gif",
                        auto_download=True,
                        allow_temporary_hosting=True,
                    ).download()
                return
            except commands.BadArgument:
                pass

        async with ctx.typing(ephemeral=True):
            dl = Downloader(
                ctx,
                source,
                auto_download=True,
                allow_temporary_hosting=True,
            )

            await dl.download()
