from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any, Dict, List
from urllib.parse import parse_qs, urlsplit

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import (
    AuthorView,
    GoogleImageData,
    LayoutPager,
    Pager,
)
from utils.google import google_json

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


IMAGE_EXTENSIONS = frozenset(
    {
        ".avif",
        ".bmp",
        ".gif",
        ".ico",
        ".jfif",
        ".jpeg",
        ".jpg",
        ".png",
        ".tif",
        ".tiff",
        ".webp",
    }
)


def _looks_like_image_url(value: str, mime: object) -> bool:
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
    ):
        return False
    if isinstance(mime, str) and mime.casefold().startswith("image/"):
        return True
    path = parsed.path.casefold()
    if any(path.endswith(extension) for extension in IMAGE_EXTENSIONS):
        return True
    return any(
        f".{value.casefold()}" in IMAGE_EXTENSIONS
        for value in parse_qs(parsed.query).get("format", ())
    )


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


class ImageEditModal(discord.ui.Modal, title="Edit image"):
    effects = discord.ui.TextInput(
        label="Effects (same syntax as fish run)",
        placeholder="grayscale blur -radius 3",
        max_length=500,
    )

    def __init__(self, ctx: Context, url: str):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.url = url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        command = self.ctx.bot.get_command("run")
        try:
            run = getattr(getattr(command, "cog", None), "_run_effect_pipeline", None)
            if (
                interaction.user.id != self.ctx.author.id
                or not command
                or not run
                or not await command.can_run(self.ctx)
            ):
                raise commands.BadArgument("Media effects are unavailable here.")
            await run(self.ctx, self.effects.value, source=self.url)
        except (commands.CommandError, ValueError) as error:
            await interaction.followup.send(
                str(error)[:1500],
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )


class GoogleImageLayoutSource:
    """Components V2 page source for Google image result URLs."""

    def __init__(self, ctx: Context, params: dict[str, Any]) -> None:
        self.ctx = ctx
        self.params = params
        self.entries: list[GoogleImageData] = []
        self.next_start: int | None = 1
        self._lock = asyncio.Lock()

    def get_max_pages(self) -> int:
        return 10 if self.next_start is not None else len(self.entries)

    async def prepare_page(self, page: int) -> bool:
        """Only fetch more results when navigation reaches an unloaded page."""
        async with self._lock:
            while page >= len(self.entries) and self.next_start is not None:
                start = self.next_start
                try:
                    data = await google_json(
                        self.ctx.bot.session,
                        "https://customsearch.googleapis.com/customsearch/v1",
                        keys=self.ctx.bot.config["keys"]["google"],
                        params={**self.params, "start": start},
                    )
                except commands.BadArgument:
                    if not self.entries:
                        raise
                    # Preserve the pages already returned by Google.
                    self.next_start = None
                    break
                self.next_start = None
                query = self.params["q"]
                for item in data.get("items") or []:
                    if not isinstance(item, dict):
                        continue
                    image_url = str(item.get("link") or "").strip()
                    if not _looks_like_image_url(image_url, item.get("mime")):
                        continue
                    image = item.get("image")
                    context_url = (
                        image.get("contextLink") if isinstance(image, dict) else None
                    )
                    self.entries.append(
                        GoogleImageData(
                            image_url=image_url,
                            url=str(context_url or image_url),
                            snippet=str(
                                item.get("title") or item.get("snippet") or query
                            ),
                            query=query,
                            author=self.ctx.author,
                        )
                    )
                    if len(self.entries) == 10:
                        return page < 10
                queries = data.get("queries")
                pages = queries.get("nextPage") if isinstance(queries, dict) else None
                if isinstance(pages, list) and pages and isinstance(pages[0], dict):
                    next_start = pages[0].get("startIndex")
                    if isinstance(next_start, int) and start + 10 <= next_start <= 91:
                        self.next_start = next_start
            return page < len(self.entries)

    def format_page(self, page_number: int) -> list[discord.ui.Item[Any]]:
        entry = self.entries[page_number]
        title = _image_display_text(entry.snippet)
        source_link = _image_source_link(entry.url)
        source_suffix = f" · {source_link}" if source_link else ""
        total = f"/{len(self.entries)}" if self.next_start is None else ""

        async def edit(interaction: discord.Interaction) -> None:
            await interaction.response.send_modal(
                ImageEditModal(self.ctx, entry.image_url)
            )

        button = discord.ui.Button(label="Edit")
        button.callback = edit

        return [
            discord.ui.TextDisplay(f"### {title}"),
            discord.ui.MediaGallery(discord.MediaGalleryItem(entry.image_url)),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"-# Page {page_number + 1}{total} · "
                f"Google Image search: {_image_display_text(entry.query, 300)}"
                f"{source_suffix}"
            ),
            discord.ui.ActionRow(button),
        ]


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
            "safe": (
                "off"
                if isinstance(
                    ctx.channel,
                    (
                        discord.DMChannel,
                        discord.PartialMessageable,
                        discord.GroupChannel,
                    ),
                )
                else ["active", "off"][ctx.channel.is_nsfw()]
            ),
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
        """Search Google Images. Filters: -gif, -large, -transparent, -color purple, -site example.com."""
        params = {
            "cx": self.bot.config["keys"]["google_id"],
            **_image_filters(query),
            "searchType": "image",
            "num": 10,
            "safe": (
                "off"
                if isinstance(
                    ctx.channel,
                    (
                        discord.DMChannel,
                        discord.PartialMessageable,
                        discord.GroupChannel,
                    ),
                )
                else ["active", "off"][ctx.channel.is_nsfw()]
            ),
        }

        await ctx.typing()

        source = GoogleImageLayoutSource(ctx, params)
        if not await source.prepare_page(0):
            raise commands.BadArgument("No image results found for this query.")

        pager = LayoutPager(source, ctx=ctx)
        await pager.start(ctx)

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
