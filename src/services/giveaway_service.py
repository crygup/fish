"""The same giveaway actions and permission checks serve Discord and the website."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import discord
from cachetools import TTLCache

from services import giveaway_inputs as inputs
from services.giveaway_worker import GiveawayWorker
from services.giveaways import GiveawayStore


class GiveawayService:
    def __init__(self, bot):
        self.bot = bot
        self.store = GiveawayStore(bot)
        self.worker = GiveawayWorker(self)
        self._games = TTLCache[str, tuple[str, str]](maxsize=256, ttl=3600)

    async def start(self):
        self.worker.start()

    async def stop(self):
        await self.worker.stop()

    async def require_host(self, member):
        if member.guild_permissions.manage_guild:
            return
        role_id = (await self.store.settings(member.guild.id)).get("host_role_id")
        if not role_id or not member.get_role(role_id):
            raise ValueError("You need Manage Server or the giveaway host role.")

    async def settings(self, member):
        await self.require_host(member)
        return await self.store.settings(member.guild.id)

    async def configure(self, member, **changes):
        if not member.guild_permissions.manage_guild:
            raise ValueError("You need Manage Server to change giveaway settings.")
        settings = {}
        for key, value in changes.items():
            if key in ("channel_id", "log_channel_id"):
                settings[key] = inputs.channel_for(member, value).id if value else None
            elif key == "host_role_id":
                role = inputs.role_for(member.guild, value)
                settings[key] = role.id if role else None
            elif key == "dm_winners":
                settings[key] = inputs.boolean(value)
            elif key == "claim_seconds":
                settings[key] = inputs.interval(value, "claim time")
            else:
                raise ValueError("Unknown giveaway setting.")
        return await self.store.configure(member.guild.id, **settings)

    @staticmethod
    def visible(member, row):
        if member.guild.id != row["guild_id"]:
            return False
        channel = member.guild.get_channel(row["channel_id"])
        return bool(channel and channel.permissions_for(member).view_channel)

    async def get(self, member, target):
        if isinstance(target, str):
            match = re.fullmatch(
                r"https?://(?:(?:ptb|canary)\.)?discord(?:app)?\.com/channels/(\d+)/\d+/(\d+)/?",
                target.strip("<> "),
            )
            if match and match[1] == str(member.guild.id):
                target = match[2]
        row = await self.store.get(
            member.guild.id, inputs.integer(target, "giveaway ID", 1)
        )
        if not self.visible(member, row):
            raise ValueError("Giveaway not found.")
        if row["status"] == "scheduled":
            await self.require_host(member)
        return row

    async def info(self, member, target):
        row = await self.get(member, target)
        channel = member.guild.get_channel(row["channel_id"])
        return {**row, **await self.store.participation(row, member, channel)}

    async def listing(self, member, *, active: bool | None = True, limit=25):
        rows = await self.store.listing(member.guild.id, active=active, limit=limit)
        try:
            await self.require_host(member)
        except ValueError:
            rows = [r for r in rows if r["status"] != "scheduled"]
        return [r for r in rows if self.visible(member, r)]

    async def entries(self, member, target):
        await self.require_host(member)
        row = await self.get(member, target)
        return await self.store.entries(member.guild.id, row["id"])

    async def _game(self, app_id):
        if app_id not in self._games:
            search = self.bot.get_cog("Search")
            url = f"https://store.steampowered.com/api/appdetails/?appids={app_id}&cc=us&l=english"
            result = await search._steam_json(url) if search else None
            game = (result or {}).get(app_id, {}).get("data") or {}
            if not game.get("name"):
                raise ValueError(
                    "Couldn't find that Steam game. Check the link or enter a prize name."
                )
            self._games[app_id] = game["name"][:150], game.get("header_image", "")
        return self._games[app_id]

    async def preview(self, member, form, *, now=None, existing=None):
        defaults = await self.settings(member)
        if not isinstance(form, dict):
            raise ValueError("Invalid giveaway.")
        now = (now or datetime.now(UTC)).astimezone(UTC)
        zone = await self.bot.tools.get_tzinfo(member.id) if self.bot.tools else UTC
        start, end = inputs.schedule(form, now, zone, existing)
        data = {**(existing or {}), **form}
        count = inputs.integer(data.get("winner_count", 1), "winners", 1, 20)
        options = data.get("config", {})
        config = inputs.options(
            member, options, defaults, count, (end - start).total_seconds()
        )
        ping = inputs.role_for(member.guild, config["ping_role_id"])
        channel = inputs.channel_for(
            member, data.get("channel_id") or defaults.get("channel_id"), ping
        )
        prize = inputs.text(data.get("prize"), 150, "prize")
        if not prize:
            raise ValueError("Enter a prize.")
        image = inputs.artwork(data.get("image_url"))
        game = inputs.STEAM.fullmatch(prize)
        if game:
            prize, art = await self._game(game[1])
            image = image or inputs.artwork(art)
        elif options.get("steam_url") and isinstance(options["steam_url"], str):
            game = inputs.STEAM.fullmatch(options["steam_url"])
        if game:
            config["steam_url"] = f"https://store.steampowered.com/app/{game[1]}/"
        return dict(
            guild_id=member.guild.id,
            host_id=member.id,
            channel_id=channel.id,
            prize=prize,
            description=inputs.text(data.get("description"), 1000, "description"),
            image_url=image,
            starts_at=start,
            ends_at=end,
            winner_count=count,
            config=config,
            status="scheduled" if start > now else "active",
            entry_count=0,
            winners=[],
            claimed=[],
            claim_until=None,
        )

    @staticmethod
    def _values(row):
        return {
            key: row[key]
            for key in (
                "channel_id",
                "prize",
                "description",
                "image_url",
                "starts_at",
                "ends_at",
                "winner_count",
                "config",
            )
        }

    async def create(self, member, form, *, now=None):
        preview = await self.preview(member, form, now=now)
        row = await self.store.create(
            guild_id=member.guild.id, host_id=member.id, **self._values(preview)
        )
        if row["starts_at"] <= datetime.now(UTC):
            row = await self.worker.publish(row)
        if row["status"] != "cancelled":
            await self.worker.audit(row, member, "created")
        return row

    async def edit(self, member, target, form):
        await self.require_host(member)
        row = await self.get(member, target)
        if row["status"] not in ("active", "scheduled"):
            raise ValueError("This giveaway has closed.")
        if row["status"] == "scheduled" and member.id != row["host_id"]:
            # Never change another member's escrow or schedule a ping on their behalf.
            raise ValueError("Only the original host can edit a scheduled giveaway.")
        if row["status"] == "active":
            form = {
                k: v
                for k, v in form.items()
                if k in {"prize", "description", "image_url", "duration"}
            }
        updated = await self.preview(member, form, existing=row)
        fields = self._values(updated)
        if row["status"] == "active":
            fields = {
                k: fields[k] for k in ("prize", "description", "image_url", "ends_at")
            }
        updated = await self.store.edit(member.guild.id, row["id"], member.id, **fields)
        await self.worker.audit(updated, member, "edited")
        return updated

    async def enter(self, member, target):
        row = await self.get(member, target)
        return await self.store.enter(
            member.guild.id,
            row["id"],
            member,
            member.guild.get_channel(row["channel_id"]),
        )

    async def leave(self, member, target):
        row = await self.get(member, target)
        return await self.store.leave(member.guild.id, row["id"], member.id)

    async def claim(self, member, target):
        row = await self.get(member, target)
        return await self.store.claim(
            member.guild.id,
            row["id"],
            member,
            member.guild.get_channel(row["channel_id"]),
        )

    async def _manage(self, member, target, action, user_id=None):
        await self.require_host(member)
        row = await self.get(member, target)
        if action == "cancel":
            row = await self.store.cancel(member.guild.id, row["id"], member.id)
        else:
            channel = inputs.channel_for(member, row["channel_id"])
            if action == "end":
                row = await self.store.finish(
                    member.guild.id, row["id"], member.id, channel
                )
            else:
                target_id = inputs.integer(user_id, "winner", 1) if user_id else None
                row = await self.store.reroll(
                    member.guild.id, row["id"], member.id, channel, target_id
                )
        await self.worker.audit(
            row,
            member,
            {"cancel": "cancelled", "end": "ended", "reroll": "rerolled"}[action],
        )
        return row

    async def cancel(self, member, target):
        return await self._manage(member, target, "cancel")

    async def end(self, member, target):
        return await self._manage(member, target, "end")

    async def reroll(self, member, target, user_id=None):
        return await self._manage(member, target, "reroll", user_id)

    async def templates(self, member):
        await self.require_host(member)
        templates = await self.store.templates(member.guild.id)
        return {
            name: form
            for name, form in templates.items()
            if (channel := member.guild.get_channel(form["channel_id"]))
            and channel.permissions_for(member).view_channel
        }

    async def save_template(self, member, name, data):
        name = inputs.text(name, 50, "template name")
        if not name:
            raise ValueError("Name your template.")
        row = await self.preview(member, data)
        values = self._values(row)
        seconds = round(
            (values.pop("ends_at") - values.pop("starts_at")).total_seconds()
        )
        values["duration"] = inputs.duration(seconds)
        await self.store.save_template(member.guild.id, name, member.id, values)

    async def delete_template(self, member, name):
        await self.require_host(member)
        await self.store.delete_template(
            member.guild.id, inputs.text(name, 50, "template name")
        )
