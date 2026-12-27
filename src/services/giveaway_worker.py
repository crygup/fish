"""Publish due giveaways, settle draws, then deliver committed results."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

import discord
from cachetools import TTLCache

from services.giveaway_inputs import channel_for, role_for, winner_role

log = logging.getLogger(__name__)
NONE = discord.AllowedMentions.none()


class GiveawayWorker:
    def __init__(self, service):
        self.bot, self.store, self.service = service.bot, service.store, service
        self.task = None
        self.retry = TTLCache(maxsize=1024, ttl=60)
        self._stop = asyncio.Event()

    def start(self):
        self.task = asyncio.create_task(self._run(), name="giveaway-dispatch")

    async def stop(self):
        self._stop.set()
        if self.task and not self.task.done():
            try:
                await asyncio.wait_for(self.task, timeout=5)
            except TimeoutError:
                pass

    async def _run(self):
        while not self._stop.is_set():
            try:
                if self.bot.is_ready():
                    await self.tick()
            except Exception:
                log.exception("Giveaway dispatch failed")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=3)
            except TimeoutError:
                pass

    async def tick(self):
        # Coalesce bursts of button clicks into a single edit per draw per tick.
        for load, deliver in (
            (self.store.due, self._settle),
            (self.store.pending, self._refresh),
            (self.store.role_jobs, self._award),
        ):
            for row in await load():
                if self._stop.is_set():
                    return
                key = (
                    deliver.__name__,
                    row.get("id", row.get("giveaway_id")),
                    row.get("user_id"),
                )
                if key in self.retry:
                    continue
                try:
                    await deliver(row)
                except Exception:
                    self.retry[key] = True
                    log.exception("Giveaway job %s failed; retrying", key)

    async def audit(self, row, actor, verb):
        try:
            if self.bot.is_legacy_bot or not self.bot.db_cache.guild_tracking_enabled(
                row["guild_id"]
            ):
                return
            guild = self.bot.get_guild(row["guild_id"])
            settings = await self.store.settings(row["guild_id"])
            channel = (
                guild.get_channel(settings["log_channel_id"])
                if guild and settings.get("log_channel_id")
                else None
            )
            if channel:
                embed = discord.Embed(
                    title=f"Giveaway {verb}",
                    description=row["prize"],
                    color=self.bot.embedcolor,
                )
                embed.add_field(name="Channel", value=f"<#{row['channel_id']}>")
                if actor:
                    embed.add_field(name="By", value=f"<@{actor.id}>")
                if row["winners"]:
                    embed.add_field(
                        name="Winners",
                        value=", ".join(f"<@{i}>" for i in row["winners"]),
                    )
                embed.set_footer(text=f"Giveaway #{row['id']}")
                await channel.send(embed=embed, allowed_mentions=NONE)
        except Exception:
            log.exception("Could not log giveaway %s", row["id"])

    async def publish(self, row):
        from extensions.giveaways.views import card

        gid, key = row["guild_id"], row["id"]
        async with self.store.lock(key) as acquired:
            row = await self.store.get(gid, key)
            if (
                not acquired
                or row["status"] != "scheduled"
                or row["starts_at"] > datetime.now(UTC)
            ):
                return row
            guild = self.bot.get_guild(gid)
            if not guild or guild.unavailable:
                return row
            host = guild.get_member(row["host_id"])
            try:
                if not host or row["ends_at"] <= datetime.now(UTC):
                    raise ValueError("This giveaway is no longer available.")
                await self.service.require_host(host)
                cfg = row["config"]
                ping = role_for(guild, cfg.get("ping_role_id"))
                channel = channel_for(host, row["channel_id"], ping)
                if cfg.get("winner_role_id"):
                    winner_role(host, cfg["winner_role_id"])
                post = await channel.send(
                    content=ping.mention if ping else None,
                    allowed_mentions=discord.AllowedMentions(
                        everyone=False,
                        users=False,
                        roles=[ping] if ping else False,
                        replied_user=False,
                    ),
                    nonce=f"giveaway:{key}",
                    **card(self.service, {**row, "status": "active"}),
                )
            except (discord.HTTPException, ValueError) as exc:
                # Retry unavailable Discord services. Rejected posts should never
                # keep the host's wallet reserved until the original end date.
                if isinstance(exc, discord.HTTPException) and (
                    exc.status >= 500 or exc.status == 429
                ):
                    self.retry[("_settle", key, None)] = True
                    log.warning("Retrying giveaway %s after Discord send failure", key)
                    return row
                cancelled = await self.store.cancel(gid, key, self.bot.user.id)
                await self.audit(cancelled, None, "cancelled before posting")
                return cancelled
            try:
                return await self.store.activate(gid, key, post.id)
            except ValueError:
                await post.delete()
                raise

    async def _settle(self, row):
        if row["status"] == "scheduled":
            await self.publish(row)
            return
        gid, key = row["guild_id"], row["id"]
        guild = self.bot.get_guild(gid)
        if not guild or guild.unavailable:
            return
        channel = guild.get_channel(row["channel_id"])
        async with self.store.lock(key) as acquired:
            if not acquired:
                return
            row = await self.store.get(gid, key)
            now = datetime.now(UTC)
            if row["status"] == "active" and row["ends_at"] <= now:
                if not channel:
                    updated = await self.store.cancel(gid, key, self.bot.user.id)
                else:
                    updated = await self.store.finish(
                        gid, key, self.bot.user.id, channel
                    )
            elif row["claim_until"] and row["claim_until"] <= now:
                updated = await self.store.expire(gid, key, channel)
            else:
                return
        await self.audit(updated, None, updated["event"])

    async def _refresh(self, row):
        from extensions.giveaways.views import card

        gid, key = row["guild_id"], row["id"]
        guild = self.bot.get_guild(gid)
        if not guild or guild.unavailable:
            return
        async with self.store.lock(key) as acquired:
            if not acquired:
                return
            row = await self.store.get(gid, key)
            if not row["pending"]:
                return
            channel = guild.get_channel(row["channel_id"])
            if channel and row["message_id"]:
                post = channel.get_partial_message(row["message_id"])
                try:
                    await post.edit(**card(self.service, row), allowed_mentions=NONE)
                except discord.NotFound:
                    if row["status"] == "active":
                        updated = await self.store.cancel(gid, key, self.bot.user.id)
                        await self.audit(updated, None, "cancelled (post deleted)")
                        return
                if row["announce"]:
                    await self._announce(row, channel, post)
            await self.store.notified(gid, key, row["version"])

    async def _announce(self, row, channel, post):
        users = [discord.Object(id=i) for i in row["announce"]]
        mentions = " ".join(f"<@{u.id}>" for u in users)
        claim = ""
        if row["claim_until"]:
            claim = f" Claim by {discord.utils.format_dt(row['claim_until'], 'R')}."
        await channel.send(
            f"{mentions} won [the giveaway]({post.jump_url})!{claim}",
            nonce=f"gw:{row['id']}:{row['version']}",
            allowed_mentions=discord.AllowedMentions(
                everyone=False, roles=False, users=users
            ),
        )
        if row["config"].get("dm_winners"):
            for user in users:
                member = channel.guild.get_member(user.id)
                if member and channel.permissions_for(member).view_channel:
                    try:
                        await member.send(
                            f"You won [a giveaway]({post.jump_url})!{claim}",
                            allowed_mentions=NONE,
                        )
                    except discord.HTTPException:
                        pass  # The public claim button works even when DMs are off.
        if row["config"].get("drop"):
            await self.audit(row, None, "won")

    async def _award(self, job):
        gid, key, uid = job["guild_id"], job["giveaway_id"], job["user_id"]
        guild = self.bot.get_guild(gid)
        if not guild or guild.unavailable:
            return
        async with self.store.lock(key) as acquired:
            if not acquired or not await self.store.role_pending(job):
                return
            row = await self.store.get(gid, key)
            member = guild.get_member(uid)
            role = guild.get_role(job["role_id"])
            granted = False
            try:
                if job["remove"]:
                    if role and member and member.get_role(role.id):
                        await member.remove_roles(
                            role, reason=f"Giveaway #{key} expired"
                        )
                elif role and member and not member.get_role(role.id):
                    host = guild.get_member(row["host_id"])
                    if not host:
                        raise ValueError("Host left the server.")
                    await self.service.require_host(host)
                    winner_role(host, role.id)
                    await member.add_roles(role, reason=f"Won giveaway #{key}")
                    granted = True
                elif not role or not member:
                    raise ValueError("Role or member no longer exists.")
            except (ValueError, discord.Forbidden, discord.NotFound):
                await self.audit(
                    row,
                    None,
                    "role removal failed" if job["remove"] else "role grant failed",
                )
                if job["remove"] and role and member:
                    raise
            # Only remove a timed role if this giveaway actually granted it.
            await self.store.role_done(key, uid, granted=granted)
