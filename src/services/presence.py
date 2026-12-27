"""Fishie's rotating Discord activity and command statistics."""

from __future__ import annotations

import asyncio
import random
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import discord

if TYPE_CHECKING:
    from core import Fishie

ROTATING_STATUSES: tuple[str, ...] = (
    "fish help",
    "fish anime mob psycho",
    "fish anime re:zero",
    "fish manga mob psycho",
    "fish image dr pepper",
    "fish character emilia",
    "fish remind 67 minutes",
    "fish download",
    "fish video",
    "fish post",
    "fish fm",
    "fish anilist",
    "fish caption @fishie i love dr pepper",
    "fish click",
    "fish movie the lego movie",
    "fish show cowboy bebop",
    "fish twitch follow @pge4",
    "fish highlight",
    "fish cube @fishie",
    "fish globe @fishie",
    "fish chart",
    "fish phone",
    "fish badapple",
    "fish play aint no rest for the wicked",
    "can you hear me?",
    "i love you",
    "the cake is a lie",
    "fish game portal 2",
    "{commands_ran:,} commands ran",
    "{commands_ran_today:,} commands ran today",
    "Most used command today: {command_name}",
    "did you know rawr means i love you in dinosaur",
    "i love dr pepper",
    "woof",
    "22",
    "fish game balatro",
    "fish blackjack",
    "fish show better call saul",
)
STATUS_ROTATION_INTERVAL = 60 * 30


class StatusRotation:
    def __init__(self, bot: Fishie) -> None:
        self.bot = bot
        self.index = random.randrange(len(ROTATING_STATUSES))
        self.task: asyncio.Task[None] | None = None

    async def render(self, template: str) -> str | None:
        if "{" not in template:
            return template
        today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        fetch = self.bot.pool.fetchval
        values = {}
        try:
            async with asyncio.timeout(10):
                if "{commands_ran:" in template or "{commands_ran}" in template:
                    values["commands_ran"] = await fetch(
                        "SELECT COUNT(*) FROM command_logs"
                    )
                if "{commands_ran_today" in template:
                    values["commands_ran_today"] = await fetch(
                        "SELECT COUNT(*) FROM command_logs WHERE created_at >= $1",
                        today,
                    )
                if "{command_name" in template:
                    name = await fetch(
                        """SELECT LOWER(BTRIM(command)) FROM command_logs
                           WHERE created_at >= $1 AND BTRIM(command) <> ''
                           GROUP BY 1 ORDER BY COUNT(*) DESC, 1 LIMIT 1""",
                        today,
                    )
                    if not name:
                        return None
                    values["command_name"] = name
            return template.format(**values)
        except Exception:
            self.bot.logger.exception("Could not render dynamic rotating status")
            return None

    async def next_activity(self) -> discord.CustomActivity:
        for _ in ROTATING_STATUSES:
            template = ROTATING_STATUSES[self.index]
            self.index = (self.index + 1) % len(ROTATING_STATUSES)
            if name := await self.render(template):
                return discord.CustomActivity(name=name)
        return discord.CustomActivity(name="fish help")

    def start(self) -> None:
        if self.task and not self.task.done():
            return
        if self.task and not self.task.cancelled() and (error := self.task.exception()):
            self.bot.logger.error("Status rotation stopped unexpectedly: %r", error)
        self.task = asyncio.create_task(self._run(), name="fishie-status-rotation")

    async def close(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None

    async def _run(self) -> None:
        delay = STATUS_ROTATION_INTERVAL
        while not self.bot.is_closed():
            await asyncio.sleep(delay)
            await self.bot.wait_until_ready()
            try:
                activity = await self.next_activity()
                async with asyncio.timeout(30):
                    await self.bot.change_presence(activity=activity)
                self.bot.activity = activity
                delay = STATUS_ROTATION_INTERVAL
            except Exception:
                delay = 60
                self.bot.logger.warning(
                    "Could not update status; retrying in 60 seconds", exc_info=True
                )
