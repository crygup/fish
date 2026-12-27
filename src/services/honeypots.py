"""One independently editable ban warning per server text channel."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from weakref import WeakValueDictionary

import discord

if TYPE_CHECKING:
    from core.bot import Fishie

_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
DEFAULT_TITLE = "Watch your step!"


class HoneypotError(ValueError):
    """A configuration error safe to display to a moderator."""


@dataclass(frozen=True)
class Warning:
    content: str = ""
    title: str = DEFAULT_TITLE
    body: str = (
        "Sending a message in this channel will immediately ban you from the server."
    )
    color: int | None = None
    footer: str = ""

    @property
    def embedded(self) -> bool:
        return bool(self.title or self.body or self.footer)

    def payload(self, bot: Fishie) -> dict[str, Any]:
        if not (self.content.strip() or self.title.strip() or self.body.strip()):
            raise HoneypotError("Enter warning text or an embed title or description.")
        if (
            len(self.content) > 2000
            or len(self.title) > 256
            or len(self.body) > 4096
            or len(self.footer) > 2048
        ):
            raise HoneypotError("The warning is too long. Shorten it and try again.")
        embed = None
        if self.embedded:
            embed = discord.Embed(
                title=self.title or None,
                description=self.body or None,
                color=self.color if self.color is not None else bot.embedcolor,
            )
            if self.footer:
                embed.set_footer(text=self.footer)
            if len(embed) > 6000:
                raise HoneypotError("The embed must be at most 6,000 characters.")
        return dict(
            content=self.content or None,
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )


@dataclass(frozen=True)
class HoneypotChannel:
    channel_id: int
    message_id: int | None
    warning: Warning


async def get_honeypots(bot: Fishie, guild_id: int) -> dict[int, HoneypotChannel]:
    rows = await bot.pool.fetch(
        """SELECT channel_id, warning_message_id, message_content, embed_title,
                  message_template, embed_color, embed_footer
           FROM honeypot_channels WHERE guild_id=$1 ORDER BY channel_id""",
        guild_id,
    )
    return {
        r["channel_id"]: HoneypotChannel(
            r["channel_id"],
            r["warning_message_id"],
            Warning(
                r["message_content"],
                r["embed_title"],
                r["message_template"],
                r["embed_color"],
                r["embed_footer"],
            ),
        )
        for r in rows
    }


async def _previous_message(
    bot: Fishie, channel: discord.TextChannel, previous: HoneypotChannel
) -> discord.Message | None:
    if previous.message_id:
        try:
            message = await channel.fetch_message(previous.message_id)
        except discord.NotFound:
            return None
        return message if message.author == bot.user else None
    # Older setups stored only the field text, not the ID. Never edit an
    # unrelated bot response just because it has an embed.
    if channel.permissions_for(channel.guild.me).read_message_history:
        async for message in channel.history(limit=100):
            if message.author != bot.user or not message.embeds:
                continue
            fields = message.embeds[0].fields
            if (
                len(fields) == 1
                and fields[0].name == DEFAULT_TITLE
                and fields[0].value == previous.warning.body
            ):
                return message
    return None


async def _publish(
    bot: Fishie,
    channel: discord.TextChannel,
    warning: Warning,
    previous: HoneypotChannel | None,
) -> tuple[discord.Message, bool]:
    payload = warning.payload(bot)
    try:
        if previous:
            message = await _previous_message(bot, channel, previous)
            if message:
                try:
                    return await message.edit(
                        **payload, suppress=not warning.embedded
                    ), False
                except discord.NotFound:
                    pass
        return await channel.send(**payload, suppress_embeds=not warning.embedded), True
    except discord.HTTPException as error:
        raise HoneypotError(
            "I couldn't post the warning. Check View Channel, Send Messages, "
            "Read Message History and Embed Links, then try again."
        ) from error


def can_manage(member: discord.Member) -> bool:
    permissions = member.guild_permissions
    return permissions.manage_channels and permissions.ban_members


async def save_honeypot(
    bot: Fishie,
    member: discord.Member,
    previous: HoneypotChannel | None,
    channel: discord.TextChannel | None,
    warning: Warning,
    *,
    single: bool = False,
) -> str:
    """Enable, edit, move, or disable exactly one channel, including dashboard edits."""
    guild = member.guild
    async with _locks.setdefault(guild.id, asyncio.Lock()):
        if not can_manage(member):
            raise HoneypotError("You need Manage Channels and Ban Members.")
        current = await get_honeypots(bot, guild.id)
        if single and len(current) > 1:
            raise HoneypotError("Manage individual honeypots with /config honeypot.")
        if previous and current.get(previous.channel_id) != previous:
            raise HoneypotError(
                "That honeypot changed. Reopen the panel and try again."
            )
        editing = bool(previous and channel and channel.id == previous.channel_id)
        if channel is None:
            if not previous:
                raise HoneypotError("Select a honeypot to remove.")
            await bot.pool.execute(
                "DELETE FROM honeypot_channels WHERE guild_id=$1 AND channel_id=$2",
                guild.id,
                previous.channel_id,
            )
            result = f"Disabled the honeypot in <#{previous.channel_id}>."
        else:
            if (
                channel.guild.id != guild.id
                or not channel.permissions_for(member).view_channel
            ):
                raise HoneypotError("Choose a text channel you can see in this server.")
            if channel.id in current and not editing:
                raise HoneypotError("That channel is already a honeypot.")
            if not can_manage(guild.me):
                raise HoneypotError("I need Manage Channels and Ban Members.")
            permissions = channel.permissions_for(guild.me)
            if (
                not permissions.view_channel
                or not permissions.send_messages
                or (warning.embedded and not permissions.embed_links)
            ):
                raise HoneypotError(
                    "I need access to send that warning in the selected channel."
                )
            message, created = await _publish(
                bot, channel, warning, previous if editing else None
            )
            args = (
                guild.id,
                channel.id,
                warning.body,
                message.id,
                warning.content,
                warning.title,
                warning.color,
                warning.footer,
            )
            try:
                if previous:
                    updated = await bot.pool.fetchval(
                        """UPDATE honeypot_channels SET channel_id=$2, message_template=$3,
                           warning_message_id=$4, message_content=$5, embed_title=$6,
                           embed_color=$7, embed_footer=$8 WHERE guild_id=$1 AND channel_id=$9
                           RETURNING channel_id""",
                        *args,
                        previous.channel_id,
                    )
                    if not updated:
                        raise HoneypotError(
                            "That honeypot was removed. Reopen the panel."
                        )
                else:
                    await bot.pool.execute(
                        """INSERT INTO honeypot_channels (guild_id,channel_id,message_template,
                           warning_message_id,message_content,embed_title,embed_color,embed_footer)
                           VALUES ($1,$2,$3,$4,$5,$6,$7,$8)""",
                        *args,
                    )
            except Exception:
                try:
                    if created:
                        await message.delete()
                    elif previous:
                        await message.edit(
                            **previous.warning.payload(bot),
                            suppress=not previous.warning.embedded,
                        )
                except discord.HTTPException:
                    bot.logger.warning(
                        "Could not revert honeypot warning %s", message.id
                    )
                raise
            action = (
                "Updated the warning in"
                if editing
                else "Moved the honeypot to"
                if previous
                else "Enabled the honeypot in"
            )
            result = f"{action} {channel.mention}."

        active = set(current)
        if previous:
            active.discard(previous.channel_id)
        if channel:
            active.add(channel.id)
        if active:
            bot.cached_honeypots[guild.id] = active
        else:
            bot.cached_honeypots.pop(guild.id, None)

        if previous and not editing:
            old = guild.get_channel(previous.channel_id)
            if isinstance(old, discord.TextChannel):
                try:
                    old_message = await _previous_message(bot, old, previous)
                    if old_message:
                        await old_message.delete()
                    elif not previous.message_id:
                        result += " Check the old channel for a legacy warning."
                except discord.NotFound:
                    pass
                except discord.HTTPException:
                    result += (
                        " I couldn't delete the old warning. Please remove it manually."
                    )
        return result
