"""One running review-submission count per command or auto-upload message."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Literal

import discord
from discord.ext import commands

from .upload_limits import consume_manual_uploads

if TYPE_CHECKING:
    from extensions.context import Context


class UploadProgress:
    def __init__(
        self, ctx: Context, total: int, *, reserve_extra: Callable[[int], bool] | None = None
    ) -> None:
        self.ctx = ctx
        self.total = total
        self.reserve_extra = reserve_extra
        self.uploaded = 0
        self.failures: list[str] = []
        self.message: discord.Message | None = None

    @property
    def remaining(self) -> int:
        return self.total - self.uploaded - len(self.failures)

    def expand_gallery(self, count: int) -> bool:
        """One upload slot was already charged for the source link."""
        extra = count - 1
        if extra <= 0:
            return True
        if self.total + extra > 10:
            return False
        if self.reserve_extra is not None:
            if not self.reserve_extra(extra):
                return False
        elif consume_manual_uploads(self.ctx, extra):
            return False
        self.total += extra
        return True

    async def submit(
        self, kind: Literal["post", "video"], operation: Awaitable[bool]
    ) -> None:
        try:
            submitted = await operation
        except commands.BadArgument as error:
            await self.skip(str(error))
            return
        except (discord.HTTPException, OSError):
            await self.skip("I couldn't send that file for review. Try again later.")
            return
        if not submitted:
            await self.exclude()
            return
        self.uploaded += 1
        if self.total == 1:
            description = (
                "Your video was sent for review. I will notify you by DM when it is approved or denied."
                if kind == "video"
                else "1 post sent for review. I will notify you by DM when approved or denied."
            )
            await self.ctx.send(
                description,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        await self._update()

    async def exclude(self) -> None:
        """Remove a disabled media type discovered only after resolving a URL."""
        self.total -= 1
        if self.total and not self.remaining:
            await self._update()

    async def skip(self, reason: str) -> None:
        index = self.uploaded + len(self.failures) + 1
        self.failures.append(f"File {index}: {reason[:300]}")
        if self.total == 1:
            await self.ctx.send(reason, allowed_mentions=discord.AllowedMentions.none())
            return
        await self._update()

    async def _update(self) -> None:
        skipped = len(self.failures)
        done = not self.remaining
        text = f"Uploaded **{self.uploaded}/{self.total}** files for review"
        if skipped:
            text += f" · **{skipped}** skipped"
        text += "." if done else "…"
        if done and self.uploaded:
            text += " I will notify you by DM when approved or denied."
        for failure in self.failures[:3]:
            text += f"\n-# {failure}"

        mentions = discord.AllowedMentions.none()
        if self.message is not None:
            try:
                self.message = await self.message.edit(
                    content=text, allowed_mentions=mentions
                )
                return
            except discord.NotFound:
                pass
        self.message = await self.ctx.send(text, allowed_mentions=mentions)
