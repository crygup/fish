from __future__ import annotations

import asyncio
import re
from io import BytesIO
from typing import TYPE_CHECKING, Any, Dict, List
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import (
    AuthorView,
    LayoutPager,
    Pager,
)
from utils.converters import MediaConverter
from utils.google import google_json

from .image_search import PAGE_LIMIT, ImageSearch
from .youtube_thumbnails import thumbnails, video_id

if TYPE_CHECKING:
    from core import Fishie
    from extensions.context import Context

id_converter = {
    "video": "videoId",
    "channel": "channelId",
    "playlist": "playlistId",
}

link_converter = {
    "video": "watch?v=",
    "channel": "channel/",
    "playlist": "playlist?list=",
}


def _discord_component_text(value: object, limit: int = 100) -> str:
    """Keep component labels within Discord's UTF-16 length limit."""
    text = " ".join(str(value or "").split()) or "Untitled"
    if len(text.encode("utf-16-le")) // 2 <= limit:
        return text

    suffix = "…"
    budget = limit - (len(suffix.encode("utf-16-le")) // 2)
    result = ""
    for character in text:
        candidate = result + character
        if len(candidate.encode("utf-16-le")) // 2 > budget:
            break
        result = candidate
    return result.rstrip() + suffix


def _image_display_text(value: object, limit: int = 1_500) -> str:
    """Keep Google result text safe and within Components V2 limits."""
    text = discord.utils.escape_mentions(
        discord.utils.escape_markdown(" ".join(str(value or "").split()))
    ).strip()
    if len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0].rstrip() + "…"
    return text or "Image result"


def _image_source_link(value: object) -> str:
    """Return a compact Markdown link to an image result's source page."""
    if not isinstance(value, str):
        return ""
    url = value.strip()
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
        return ""
    if parsed.username is not None or parsed.password is not None:
        return ""
    hostname = parsed.hostname.casefold().rstrip(".").removeprefix("www.")
    if not hostname:
        return ""
    safe_hostname = discord.utils.escape_markdown(hostname)
    safe_url = url.replace("(", "%28").replace(")", "%29")
    return f"[{safe_hostname}]({safe_url})"


def _image_filters(query: str) -> dict[str, str]:
    filters = {
        "-gif": ("fileType", "gif"),
        "-large": ("imgSize", "large"),
        "-transparent": ("imgColorType", "trans"),
    }
    params: dict[str, str] = {}
    tokens = iter(query.split())
    words = []
    for token in tokens:
        flag = token.casefold()
        if flag in filters:
            key, value = filters[flag]
            params[key] = value
        elif flag in {"-color", "-colour"}:
            colors = (
                "black blue brown gray green orange pink purple red teal white yellow"
            )
            color = next(tokens, "").lower()
            if color == "grey":
                color = "gray"
            if color not in colors.split():
                raise commands.BadArgument(f"Choose a color: {colors}.")
            params["imgDominantColor"] = color
        elif flag == "-site":
            site = next(tokens, "").lower()
            if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,63}", site):
                raise commands.BadArgument("Specify a domain like `-site pixiv.net`.")
            params.update(siteSearch=site, siteSearchFilter="i")
        else:
            words.append(token)
    if not words:
        raise commands.BadArgument("What images should I search for?")
    return {"q": " ".join(words), **params}


def _safe_search(ctx: Context) -> bool:
    channel = ctx.channel
    return not isinstance(
        channel, (discord.DMChannel, discord.PartialMessageable, discord.GroupChannel)
    ) and not channel.is_nsfw()


class GoogleImageLayoutSource(ImageSearch):
    def __init__(self, ctx: Context, filters: dict[str, str]) -> None:
        super().__init__(
            ctx.bot.session,
            ctx.bot.config["keys"],
            filters,
            safe=_safe_search(ctx),
        )
        self.attach = ctx.bot_permissions.attach_files

    def filename(self, page: int) -> str:
        return f"image-{page + 1}.{self.entries[page].extension}"

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        entry = self.entries[page_number]
        query = self.filters["q"]
        title = _image_display_text(entry.candidate.title or query)
        source_link = _image_source_link(entry.candidate.source)
        source_suffix = f" · {source_link}" if source_link else ""
        media = (
            f"attachment://{self.filename(page_number)}" if self.attach else entry.url
        )
        return [
            discord.ui.TextDisplay(f"### {title}"),
            discord.ui.MediaGallery(discord.MediaGalleryItem(media)),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"-# Page {page_number + 1}/{self.get_max_pages()} · "
                f"Google Image search: {_image_display_text(query, 300)}"
                f"{source_suffix}"
            ),
        ]


class ImagePager(LayoutPager):
    source: GoogleImageLayoutSource
    _page_count_update: asyncio.Task[None] | None = None

    def _file(self) -> discord.File:
        return discord.File(
            BytesIO(self.source.entries[self.page].data),
            filename=self.source.filename(self.page),
        )

    async def start(self, _ctx: Context | None = None, *, e: bool = False) -> None:
        initial_count = self.page_count
        self.message = await self.ctx.send(
            view=self,
            ephemeral=e,
            allowed_mentions=discord.AllowedMentions.none(),
            file=self._file() if self.source.attach else None,
        )
        if initial_count == PAGE_LIMIT and len(self.source.entries) < PAGE_LIMIT:
            self._page_count_update = asyncio.create_task(self._finish_pages())

    async def _finish_pages(self) -> None:
        # A rare search may exhaust all providers before reaching page ten.
        if await self.source.prepare_page(PAGE_LIMIT - 1):
            return
        if self.message and not self.is_finished():
            self._render()
            try:
                await self.message.edit(
                    view=self, allowed_mentions=discord.AllowedMentions.none()
                )
            except discord.HTTPException:
                pass

    async def _edit_from_interaction(self, interaction: discord.Interaction) -> None:
        if not self.source.attach:
            return await super()._edit_from_interaction(interaction)
        self._render()
        # Navigation is deferred by LayoutPager, including page-number submissions.
        await interaction.edit_original_response(
            view=self,
            attachments=[self._file()],
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def stop(self) -> None:
        if self._page_count_update:
            self._page_count_update.cancel()
        self.source.close()
        super().stop()


class Google(Cog):
    def __init__(self, bot: Fishie) -> None:
        self.bot = bot

    @commands.hybrid_command(name="google")
    @app_commands.describe(query="Search terms to look up on the web.")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def google(self, ctx: Context, *, query: str):
        """Search the web with Google."""

        url = "https://customsearch.googleapis.com/customsearch/v1"
        params = {
            "cx": self.bot.config["keys"]["google_id"],
            "q": query,
            "safe": "active" if _safe_search(ctx) else "off",
        }
        await ctx.typing()

        data = await google_json(
            self.bot.session,
            url,
            keys=self.bot.config["keys"]["google"],
            params=params,
        )

        embed = discord.Embed(color=discord.Colour.pink())
        embed.set_footer(
            text=f"About {data['searchInformation']['formattedTotalResults']} results ({data['searchInformation']['formattedSearchTime']} seconds)"
        )

        embed.title = f"Google Search - {query}"[:256]

        text = ""
        items = data["items"]

        added = 0
        for item in items:
            if added == 5:
                break
            try:
                text += f"[{item['title']}]({item['link']})\n{item['snippet']}\n\n"
                added += 1
            except KeyError:
                continue
        embed.description = text

        await ctx.send(embed=embed)

    @commands.hybrid_command(
        name="image",
        aliases=("img", "i"),
        extras={"google-command": True},
    )
    @app_commands.describe(
        query="Search terms, optionally with -gif, -large, -transparent, -color purple or -site example.com."
    )
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def google_image(self, ctx: Context, *, query: str):
        """Search Google Images.

        -# -gif  Animated GIFs only.
        -# -large  Large images only.
        -# -transparent  Images with a transparent background.
        -# -color  Filter by color, e.g. -color purple.
        -# -site  Search one site, e.g. -site example.com.
        """
        source = GoogleImageLayoutSource(ctx, _image_filters(query))
        await ctx.typing()
        try:
            if not await source.prepare_page(0):
                raise commands.BadArgument("No images found.")
            await ImagePager(source, ctx=ctx).start(ctx)
        except BaseException:
            source.close()
            raise

    async def search_method(
        self,
        ctx: Context,
        query: str,
        type: str,
    ):
        url = "https://www.googleapis.com/youtube/v3/search"
        params = {
            "q": query,
            "part": "snippet",
            "type": type,
            "maxResults": 25,
        }

        await ctx.typing()
        data = await google_json(
            self.bot.session,
            url,
            keys=self.bot.config["keys"]["google"],
            params=params,
        )
        try:
            url = f"https://www.youtube.com/{link_converter[type]}{data['items'][0]['id'][id_converter[type]]}"
        except (IndexError, KeyError):
            raise commands.BadArgument("Couldn't find any results.")

        videos = data["items"]
        view = YoutubeView(ctx, videos, type)
        await ctx.send(url, view=view)

    @commands.hybrid_group(
        name="youtube",
        aliases=("yt",),
        fallback="video",
        extras={"google-command": True},
    )
    @app_commands.describe(query="Video to search for")
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    async def youtube(self, ctx: Context, *, query: str):
        """Search YouTube videos."""
        await self.search_method(ctx, query, "video")

    @youtube.command(
        name="channel",
        aliases=("ch",),
        description="Search for a YouTube channel.",
    )
    @app_commands.describe(query="Channel to search for")
    async def youtube_channel(self, ctx: Context, *, query: str):
        await self.search_method(ctx, query, "channel")

    @youtube.command(
        name="playlist",
        aliases=("pl",),
        description="Search for a YouTube playlist.",
    )
    @app_commands.describe(query="Playlist to search for")
    async def youtube_playlist(self, ctx: Context, *, query: str):
        await self.search_method(ctx, query, "playlist")

    @commands.command(
        name="thumbnail",
        aliases=("thumbnails", "ytthumb", "ytthumbnail"),
        hidden=True,
        extras={"alias_for": "youtube thumbnail"},
    )
    async def thumbnail(self, ctx: Context) -> None:
        # Leave the input unread so the subcommand handles replies, checks and cooldowns.
        await self.youtube_thumbnail.invoke(ctx)

    # An empty text argument means "use the reply"; Discord still requires video.
    @youtube.command(
        name="thumbnail",
        aliases=("thumb", "thumbnails"),
        rest_is_raw=True,
        usage="[video]",
    )
    @app_commands.describe(video="YouTube video link or ID")
    @commands.cooldown(1, 3, commands.BucketType.user)
    async def youtube_thumbnail(
        self,
        ctx: Context,
        *,
        video: str = commands.parameter(
            description="YouTube video link or ID. Defaults to a replied-to video.",
        ),
    ) -> None:
        """Get a video's thumbnail and any public A/B variants."""
        video = video.strip()
        key = video_id(video) if video else None
        if not video and ctx.ref:
            for link in MediaConverter.message_links(ctx.ref):
                if key := video_id(link):
                    break
        if not key:
            if ctx.interaction:
                raise commands.BadArgument("Enter a YouTube video link or ID.")
            raise commands.BadArgument(
                "Send a YouTube link or video ID, or reply to a video link."
            )
        async with ctx.typing():
            images = await thumbnails(key)
        if not images:
            raise commands.BadArgument(
                "Couldn't find a public thumbnail for that video."
            )
        await ctx.send(
            files=[
                discord.File(BytesIO(data), filename=f"{key}-{index}.jpg")
                for index, data in enumerate(images, 1)
            ]
        )


class YoutubeDropdown(discord.ui.Select):
    def __init__(self, videos: List[Dict[Any, Any]], type: str):
        self._type = type
        self.videos = videos

        start = 0
        options = []
        for vid in videos:
            options.append(
                discord.SelectOption(
                    label=_discord_component_text(vid["snippet"].get("title")),
                    value=str(start),
                    emoji="<:yt:1097399470842466334>",
                )
            )
            start += 1

        super().__init__(
            placeholder=_discord_component_text(videos[0]["snippet"].get("title")),
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> Any:
        if interaction.message is None:
            await interaction.response.defer()
            return

        index = self.values[0]
        link = link_converter[self._type]
        data = self.videos[int(index)]
        url = f"https://www.youtube.com/{link}{data['id'][id_converter[self._type]]}"
        self.placeholder = data["snippet"]["title"]
        await interaction.message.edit(content=url, view=self.view)
        await interaction.response.defer()


class YoutubeView(AuthorView):
    def __init__(self, ctx: Context, videos: List[Dict[Any, Any]], type):
        super().__init__(ctx=ctx)
        self.add_item(YoutubeDropdown(videos, type))
