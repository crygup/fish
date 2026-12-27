from __future__ import annotations

import discord
from discord.ext import commands

from core import Cog, is_operational_guild


class Reactions(Cog):
    @commands.Cog.listener("on_message")
    async def add_reactions(self, message: discord.Message):
        if self.bot.is_legacy_bot:
            return
        if is_operational_guild(message):
            return
        if message.guild is None:
            return

        if message.guild.id not in self.bot.db_cache.auto_reaction_guilds:
            return
        if not self.bot.db_cache.auto_reaction_channel_allowed(
            message.guild.id, message.channel.id
        ):
            return

        if message.attachments:
            await self.bot.add_reactions(
                message, ["\U00002b06\U0000fe0f", "\U00002b07\U0000fe0f"]
            )

        for embed in message.embeds:
            if embed.type != "rich":
                await self.bot.add_reactions(
                    message, ["\U00002b06\U0000fe0f", "\U00002b07\U0000fe0f"]
                )

    @commands.Cog.listener("on_message_edit")
    async def reaction_edit(self, _, message: discord.Message):
        await self.add_reactions(message)
