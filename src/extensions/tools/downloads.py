from __future__ import annotations

import re
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import (
    Downloader,
    KlipyUrlConverter,
    MediaConverter,
    TenorUrlConverter,
    is_discord_media_url,
)
from utils.hosted_media import compression_limit
from utils.media_edits import MediaEdit
from utils.media_sites import media_site

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context


_TENOR_DISCORD_PROXY_RE = re.compile(
    r"^images-ext-\d+\.discordapp\.(?:net|com)$", re.IGNORECASE
)


class DownloadFlags(commands.FlagConverter, delimiter=" ", prefix="-"):
    url: str | None = commands.flag(
        positional=True,
        default=None,
        description="Media link. Leave blank to use a reply or recent link.",
    )

    @classmethod
    def parse_flags(cls, argument: str, *, ignore_extra: bool = True):
        argument = re.sub(r"(?<!\S)--compress(?=\s|$)", "-compress", argument)
        argument = re.sub(r"(?<!\S)-compress(?=\s*(?:-|$))", "-compress auto", argument)
        argument = re.sub(
            r"(?<!\S)-(mute|hidden|ignore_checks)(?=\s*(?:-|$))", r"-\1 true", argument
        )
        return super().parse_flags(argument, ignore_extra=ignore_extra)

    start: str | None = commands.flag(
        default=None, description="Start time in seconds or M:SS."
    )
    end: str | None = commands.flag(
        default=None, description="End time in seconds or M:SS."
    )
    last: str | None = commands.flag(
        default=None, description="Keep the last part, in seconds or M:SS."
    )
    mute: bool = commands.flag(
        default=False, description="Remove audio from the video.", max_args=1
    )
    compress: str | None = commands.flag(
        default=None,
        description="Use auto for the server upload limit or enter a size, e.g. 8mb.",
    )
    format: Literal["mp4", "mp3", "webm", "gif", "mkv"] = commands.flag(
        description="File format. Klipy and Tenor videos are always GIFs.",
        default="mp4",
    )
    title: str | None = commands.flag(
        description="File name.",
        default=None,
    )
    ignore_checks: bool = commands.flag(
        description="Owner only. Allow downloads above Discord's upload limit.",
        default=False,
    )
    hidden: bool = commands.flag(
        description="Only show the download to you.", default=False
    )


class Downloads(Cog):
    async def download_message(
        self, interaction: discord.Interaction[Fishie], message: discord.Message
    ) -> None:
        """Download only from the message selected in Discord's Apps menu."""
        ctx = cast("Context", await self.bot.get_context(interaction))
        ctx.command = self.download
        try:
            if not await self.download.can_run(ctx):
                raise commands.CheckFailure("Downloads are unavailable here.")
            await interaction.response.defer(ephemeral=True, thinking=True)
            url = await self._message_url(ctx, message)
            if not url:
                interaction.command_failed = True
                await ctx.send(
                    "No supported media link in that message.",
                    ephemeral=True,
                )
                return

            # Use the normal defaults, never interpret the selected message as flags.
            flags = await DownloadFlags.convert(ctx, "")
            flags.url = url
            flags.hidden = True
            await self.download(ctx, flags=flags)
        except commands.CheckFailure as error:
            interaction.command_failed = True
            await ctx.send(
                str(error),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except commands.CommandError as error:
            interaction.command_failed = True
            await self.download.dispatch_error(ctx, error)
        except Exception as error:
            interaction.command_failed = True
            await self.download.dispatch_error(ctx, commands.CommandInvokeError(error))

    async def _message_url(self, ctx: Context, message: discord.Message) -> str | None:
        for candidate in MediaConverter.message_links(message):
            try:
                parsed = urlsplit(candidate)
            except ValueError:
                continue
            hostname = (parsed.hostname or "").lower().rstrip(".")
            if parsed.scheme.lower() not in {"http", "https"} or is_discord_media_url(
                candidate
            ):
                continue
            if media_site(candidate):
                return candidate
            if _TENOR_DISCORD_PROXY_RE.fullmatch(hostname):
                # TenorUrlConverter unwraps Discord's proxy URL and validates
                # that it points to an original Tenor GIF.
                try:
                    await TenorUrlConverter().convert(ctx, candidate)
                except commands.BadArgument:
                    continue
                return candidate
        return None

    async def _find_recent_url(self, ctx: Context) -> str | None:
        """Find the first supported URL in a reply or the five latest messages."""
        current = getattr(ctx, "message", None)
        messages: list[discord.Message] = []
        seen: set[int] = set()

        def add(message: object) -> None:
            if not isinstance(message, discord.Message) or message.id in seen:
                return
            seen.add(message.id)
            messages.append(message)

        reference = getattr(current, "reference", None)
        if reference is not None and getattr(reference, "message_id", None):
            replied = getattr(reference, "resolved", None)
            if not isinstance(replied, discord.Message):
                try:
                    replied = await ctx.fetch_message(reference.message_id)
                except (discord.HTTPException, discord.NotFound, AttributeError):
                    replied = None
            add(replied)

        try:
            recent_count = 0
            async for message in ctx.history(limit=6):
                if current is not None and message.id == current.id:
                    continue
                add(message)
                recent_count += 1
                if recent_count >= 5:
                    break
        except (discord.HTTPException, discord.NotFound, AttributeError, TypeError):
            pass

        for message in messages:
            url = await self._message_url(ctx, message)
            if url:
                return url
        return None

    @commands.hybrid_command(
        name="download",
        aliases=("dl",),
        enabled=True,
        extras={
            "usage": "[url] [-start 1:20 -end 1:45 | -last 30] [-mute] [-compress [size]] [-format mp4 -title <name> -ignore_checks -hidden]"
        },
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def download(
        self,
        ctx: Context,
        *,
        flags: DownloadFlags,
    ):
        """Download media from a supported website.

        -# -format    MP4, MP3, WebM, GIF or MKV.
        -# -start and -end   Keep a section, e.g. -start 1:20 -end 1:45.
        -# -last      Keep the last N seconds instead.
        -# -mute      Remove audio.
        -# -compress  Fit the server upload limit, or set a size with -compress 8mb.
        -# -title     Rename the file.
        -# -ignore_checks  Owner only. Allow temporary hosting above Discord's limit.
        -# -hidden    Hide the response when using the app command.
        """

        url = flags.url
        try:
            limit = (
                compression_limit(ctx, flags.compress)
                if flags.compress is not None
                else None
            )
            edit = MediaEdit.parse(
                flags.start, flags.end, flags.last, flags.mute, limit
            )
        except ValueError as exc:
            raise commands.BadArgument(str(exc)) from exc
        if flags.format == "mp3" and flags.mute:
            raise commands.BadArgument("MP3 output can't be muted.")
        ignore_checks = bool(flags.ignore_checks)
        if ignore_checks and not await ctx.bot.is_owner(ctx.author):
            raise commands.BadArgument("Only the bot owner can use **-ignore_checks**.")

        # A leading bot mention is also a command prefix. "Download this"
        # must use the specified link or reply, never unrelated channel history.
        target = re.fullmatch(
            r"(?:this|that|it)(?: (?:video|vid|clip|shorts?|reel|file|link|image))?"
            r"(?:[:\s]+(?P<link><?https?://\S+))?(?:,? (?:for me )?(?:please|pls|plz)| for me)?[?!.]*",
            (url or "").strip(),
            re.I,
        )
        if target and not ctx.interaction:
            if ctx.message.edited_at:
                raise commands.BadArgument("Send a new message to do that.")
            url = target["link"]
            if not url:
                ref = ctx.message.reference
                if not ref or not ref.message_id or ref.channel_id != ctx.channel.id:
                    raise commands.BadArgument("Send the link or reply to it.")
                source = await MediaConverter.reply_message(ctx)
                if source is None:
                    raise commands.BadArgument("I can't see that message anymore.")
                url = await self._message_url(ctx, source)
                if not url:
                    raise commands.BadArgument("Reply to a supported download link.")
        if not url:
            url = await self._find_recent_url(ctx)
            if not url:
                raise commands.BadArgument("Send the link or reply to it.")

        url = url.strip().strip("<>")
        if is_discord_media_url(url):
            return

        source_url = url
        async with ctx.typing(ephemeral=flags.hidden):
            try:
                url = await TenorUrlConverter().convert(ctx, source_url)
            except commands.BadArgument:
                pass
            else:
                if edit != MediaEdit():
                    if flags.format == "mp3":
                        raise commands.BadArgument("Tenor GIFs have no audio.")
                    await Downloader(
                        ctx,
                        url,
                        format="gif" if flags.format == "mp4" else flags.format,
                        filename=flags.title,
                        hidden=flags.hidden,
                        allow_temporary_hosting=True,
                        ignore_checks=ignore_checks,
                        edit=edit,
                    ).download()
                    return
                if flags.format == "mkv":
                    raise commands.BadArgument(
                        "Use the video downloader for MKV output."
                    )
                await Downloader(
                    ctx,
                    url,
                    hidden=flags.hidden,
                    allow_temporary_hosting=True,
                    ignore_checks=ignore_checks,
                ).send_tenor_gif(source_url)
                return

            # Resolve Klipy pages to their direct media URL before yt-dlp sees
            # them. This avoids sending the Cloudflare-protected HTML page to
            # the generic extractor.
            try:
                url = await KlipyUrlConverter(flags.format).convert(ctx, url)
            except commands.BadArgument:
                pass

            dl = Downloader(
                ctx,
                url,
                edit=edit,
                format=flags.format,
                filename=flags.title,
                hidden=flags.hidden,
                allow_temporary_hosting=True,
                ignore_checks=ignore_checks,
            )

            await dl.download()
