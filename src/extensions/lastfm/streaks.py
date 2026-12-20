"""Consecutive Last.fm plays, reconstructed on demand without storing scrobbles."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import LayoutPager, plural
from utils.discovery import Results, label

from .lyrics import _discord_user_id, _lastfm_artist_url, _lastfm_track_url
from .top import _track_value

if TYPE_CHECKING:
    from extensions.context import Context


HISTORY_MINIMUM = 25
PAGE_SIZE = 200
UNAVAILABLE = "Last.fm is unavailable right now. Try again shortly."
RATE_LIMITED = "Last.fm is rate limited. Try again in a minute."
CHECK_PROFILE = "Check the Last.fm username and profile visibility."
PROFILE = re.compile(
    r"(?:(?:https?://)?(?:www\.)?last\.fm/user/|lfm:)([\w-]{1,32})/?", re.I
)


def _listener(ctx: Context, arguments: str, history: bool) -> tuple[str, str]:
    user_id = None
    username = None
    artist = []
    for token in arguments.split():
        target = _discord_user_id(token)
        profile = PROFILE.fullmatch(token)
        if not (target or profile):
            if history:
                artist.append(token)
                continue
            if not re.fullmatch(r"[\w-]{1,32}", token):
                raise commands.BadArgument(
                    "Provide a Discord user or Last.fm username or profile link."
                )
        if username or user_id:
            raise commands.BadArgument("Choose one listener.")
        user_id = target
        if not target:
            username = profile[1] if profile else token
    if not username:
        username = ctx.bot.db_cache.lastfm.get(user_id or ctx.author.id)
        if not username:
            if user_id and user_id != ctx.author.id:
                raise commands.BadArgument("That user hasn't connected Last.fm.")
            raise commands.BadArgument(
                "Connect your Last.fm account with `fish accounts` first."
            )
    return username, " ".join(artist)


@dataclass(slots=True)
class _Run:
    kind: str
    artist: str
    name: str
    newest: int
    start: int
    end: int
    count: int = 1

    def line(self, *, partial: bool, show_artist: bool) -> str:
        url = _lastfm_artist_url(self.artist)
        if self.kind == "Album":
            url += "/" + quote(self.name, safe="")
        elif self.kind == "Track":
            url = _lastfm_track_url(self.artist, self.name)
        name = label(self.name, 52)
        if len(url) <= 120:
            name = f"[{name}]({url})"
        if show_artist and self.kind != "Artist":
            name = f"{label(self.artist, 36)} — {name}"
        count = f"{self.count:,}" + ("+" if partial else "")
        return f"{self.kind} · **{name}** · {count} {plural(self.count, False):play}"


class _StreakScan:
    def __init__(self, username: str, artist: str, history: bool):
        self.username = username
        self.artist = artist
        self.history = history
        self.cutoff = int(time.time())
        self.page = 1
        self.more = True
        self.seen = 0
        self.playing = False
        self.active: dict[str, _Run] = {}
        self.matches: list[_Run] = []

    def add(self, track: dict[str, Any], when: int | None) -> None:
        if when is None:
            # Last.fm can repeat the undated now-playing item on every page.
            if self.history or self.seen:
                return
            self.playing = True
            when = self.cutoff
        artist = _track_value(track.get("artist"), "#text", "name").strip()
        names = {
            "Artist": artist,
            "Album": _track_value(track.get("album"), "#text", "name").strip(),
            "Track": str(track.get("name") or "").strip(),
        }
        for kind, name in names.items():
            run = self.active.get(kind)
            if (
                run
                and run.artist.casefold() == artist.casefold()
                and run.name.casefold() == name.casefold()
            ):
                run.count += 1
                run.start = when
            else:
                self.active.pop(kind, None)
                if not artist or not name or (self.seen and not self.history):
                    continue
                run = self.active[kind] = _Run(
                    kind, artist, name, self.seen, when, when
                )
            # Apply the artist filter after detecting breaks, never to the input.
            if (
                run.count == (HISTORY_MINIMUM if self.history else 2)
                and self.artist.casefold() in artist.casefold()
            ):
                self.matches.append(run)
        self.seen += 1

    async def load(self, ctx: Context) -> None:
        # Bound each button click, retaining open runs across API page boundaries.
        initial = len(self.matches)
        for _ in range(3):
            params = {
                "method": "user.getrecenttracks",
                "user": self.username,
                "limit": PAGE_SIZE,
                "page": self.page,
            }
            if self.history or self.page > 1:
                params["to"] = self.cutoff
            try:
                response = await ctx.bot.lfm_get(params)
            except aiohttp.ClientResponseError as error:
                if error.status == 429:
                    raise commands.BadArgument(RATE_LIMITED) from None
                if error.status in (400, 403, 404):
                    raise commands.BadArgument(CHECK_PROFILE) from None
                raise commands.BadArgument(UNAVAILABLE) from None
            except (aiohttp.ClientError, TimeoutError, ValueError):
                raise commands.BadArgument(UNAVAILABLE) from None
            if response.get("error"):
                message = {"6": CHECK_PROFILE, "17": CHECK_PROFILE, "29": RATE_LIMITED}
                raise commands.BadArgument(
                    message.get(str(response["error"]), UNAVAILABLE)
                )
            recent = response.get("recenttracks")
            if not isinstance(recent, dict):
                raise commands.BadArgument(UNAVAILABLE)
            tracks = recent.get("track") or []
            if isinstance(tracks, dict):
                tracks = [tracks]
            # Validate the page before advancing the scan. A malformed record
            # must not join separate runs or double-count plays on retry.
            try:
                total = int((recent.get("@attr") or {}).get("totalPages") or 1)
                timestamps = [
                    (
                        None
                        if str((track.get("@attr") or {}).get("nowplaying")).lower()
                        == "true"
                        else int(track["date"]["uts"])
                    )
                    for track in tracks
                ]
            except (AttributeError, KeyError, TypeError, ValueError):
                raise commands.BadArgument(UNAVAILABLE) from None
            for track, when in zip(tracks, timestamps):
                self.add(track, when)
                if not self.history and self.seen and not self.active:
                    self.more = False
                    return
            self.more = bool(tracks) and self.page < total
            self.page += 1
            if not self.more or len(self.matches) >= initial + 4:
                break

    def results(self) -> Results:
        listener = f"[{label(self.username)}](https://www.last.fm/user/{quote(self.username, safe='')}/library)"
        if not self.seen:
            raise commands.BadArgument(
                f"No scrobbles found for **{label(self.username)}**."
            )
        if not self.history:
            rows = [
                run.line(
                    partial=self.more and self.active.get(run.kind) is run,
                    show_artist=False,
                )
                for run in self.matches
            ]
            footer = ""
            if rows:
                earliest = min(run.start for run in self.matches)
                footer = (
                    f"{'Since at least' if self.more else 'Started'} <t:{earliest}:R>"
                )
                if self.playing:
                    footer += " · Includes the track playing now"
            return Results(
                f"Listening streak for {listener}",
                rows
                or [
                    "No active streak. Play the same artist, album or track twice in a row."
                ],
                footer=footer,
            )

        # Coincident artist, album and track runs share one date range.
        groups: dict[tuple[int, int], list[_Run]] = {}
        for run in self.matches:
            groups.setdefault((run.newest, run.count), []).append(run)
        rows = []
        for group in groups.values():
            first = group[0]
            partial = self.more and self.active.get(first.kind) is first
            lines = [
                run.line(partial=partial, show_artist=first.kind != "Artist")
                for run in group
            ]
            lines.append(
                f"-# {'Since at least ' if partial else ''}<t:{first.start}:f> → <t:{first.end}:f>"
            )
            rows.append("\n".join(lines))
        return Results(
            f"Streak history for {listener}",
            rows or ["No matching streaks in the plays checked."],
            details=f"Artist: **{label(self.artist)}**" if self.artist else "",
            footer=f"{HISTORY_MINIMUM}+ consecutive plays · {self.seen:,} scrobbles checked",
            per_page=4,
        )


class _StreakPager(LayoutPager):
    def __init__(self, ctx: Context, scan: _StreakScan):
        self.scan = scan
        self.loading = False
        super().__init__(scan.results(), ctx=ctx)

    def _page_items(self) -> list[discord.ui.Item[Any]]:
        items = super()._page_items()
        if self.scan.more and self.page == self.page_count - 1:
            button = discord.ui.Button(label="Load older plays")
            button.callback = self._older
            items.append(discord.ui.ActionRow(button))
        return items

    async def _older(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        if self.loading or not self.scan.more:
            return
        self.loading = True
        try:
            await self.scan.load(self.ctx)
            self.source = self.scan.results()
            await self._set_layout_page(interaction, self.page)
        except commands.BadArgument as error:
            await interaction.followup.send(str(error), ephemeral=True)
        finally:
            self.loading = False

    async def on_timeout(self) -> None:
        for item in self.walk_children():
            if isinstance(item, discord.ui.Button):
                item.disabled = True
        await super().on_timeout()


class Streaks(Cog):
    async def _show_streak(
        self, ctx: Context, arguments: str, *, history: bool
    ) -> None:
        username, artist = _listener(ctx, arguments, history)
        scan = _StreakScan(username, artist, history)
        async with ctx.typing():
            await scan.load(ctx)
        await _StreakPager(ctx, scan).start()

    @commands.hybrid_group(name="streak", aliases=("str",), fallback="current")
    @commands.cooldown(1, 4, commands.BucketType.user)
    async def streak(
        self,
        ctx: Context,
        *,
        user: str = commands.param(
            default="",
            description="Discord user, Last.fm username or profile link. Defaults to you.",
        ),
    ) -> None:
        """Show consecutive Last.fm plays of the same artist, album and track."""
        await self._show_streak(ctx, user, history=False)

    @streak.command(
        name="history",
        aliases=("h",),
        extras={"usage": "[@user|lfm:username] [artist]"},
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    @app_commands.describe(
        user="Discord listener. Defaults to your linked account.",
        arguments="Artist to filter by. Use lfm:username to choose a Last.fm listener.",
    )
    @app_commands.rename(arguments="artist")
    async def streak_history(
        self, ctx: Context, user: discord.User | None = None, *, arguments: str = ""
    ) -> None:
        """Browse Last.fm streaks of 25+ plays, optionally filtered by artist."""
        if user:
            arguments = f"{user.mention} {arguments}"
        await self._show_streak(ctx, arguments, history=True)

    @commands.command(
        name="streakhistory",
        aliases=("strs", "streaks"),
        extras={"usage": "[@user|lfm:username] [artist]"},
    )
    @commands.cooldown(1, 5, commands.BucketType.user)
    async def streakhistory(self, ctx: Context, *, arguments: str = "") -> None:
        """Browse Last.fm streaks of 25+ plays, optionally filtered by artist."""
        await self._show_streak(ctx, arguments, history=True)
