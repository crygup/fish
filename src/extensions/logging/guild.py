from __future__ import annotations

import asyncio
from io import BytesIO

import discord
from discord.ext import commands

from core import Cog, is_operational_guild
from core.handoff import is_legacy_instance
from utils import resize_to_limit

from .webhooks import send_tracked_image


class Guild(Cog):
    async def add_icon(
        self,
        guild: discord.Guild,
        asset: discord.Asset,
    ):
        if await self.bot.pool.fetchval(
            "SELECT 1 FROM guild_icons WHERE guild_id=$1 AND icon_key=$2",
            guild.id,
            asset.key,
        ):
            return
        try:
            image = await asyncio.to_thread(
                resize_to_limit, BytesIO(await asset.read()), 8388608
            )
            message = await send_tracked_image(
                self.bot,
                f"{guild.name} | {guild.id} | {guild.member_count or 0:,} | {discord.utils.format_dt(discord.utils.utcnow())}",
                image,
                f"{guild.id}_{asset.key}.png",
            )
        except discord.HTTPException:
            return
        if message is None:
            return

        sql = """
        INSERT INTO guild_icons(guild_id, icon_key, created_at, icon)
        VALUES($1, $2, $3, $4) ON CONFLICT DO NOTHING"""

        await self.bot.pool.execute(
            sql,
            guild.id,
            asset.key,
            discord.utils.utcnow(),
            message.attachments[0].url,
        )

    @commands.Cog.listener("on_guild_update")
    async def icon_update(self, before_g: discord.Guild, after_g: discord.Guild):
        if is_legacy_instance(self.bot):
            return
        if is_operational_guild(after_g):
            return
        if after_g.icon is None:
            return

        if before_g.icon and before_g.icon == after_g.icon:
            return

        if not self.bot.db_cache.guild_tracking_enabled(after_g.id, "icon"):
            return

        await self.add_icon(after_g, after_g.icon)

    async def add_name(self, guild: discord.Guild):
        sql = """
        INSERT INTO guild_name_logs(guild_id, name, created_at)
        VALUES($1, $2, $3)"""

        await self.bot.pool.execute(sql, guild.id, guild.name, discord.utils.utcnow())

    @commands.Cog.listener("on_guild_update")
    async def name_update(self, before_g: discord.Guild, after_g: discord.Guild):
        if is_legacy_instance(self.bot):
            return
        if is_operational_guild(after_g):
            return
        if before_g.name == after_g.name:
            return

        if not self.bot.db_cache.guild_tracking_enabled(after_g.id, "name"):
            return

        await self.add_name(after_g)
