from __future__ import annotations

import asyncio
import math
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils import apple_music, spotify, youtube
from utils.discovery import Results, label
from utils.recognition import sample

from .lyrics import _discord_user_id, _lastfm_track_url

if TYPE_CHECKING:
    from extensions.context import Context


class MusicDiscovery(Cog):
    if TYPE_CHECKING:

        async def _external_links(
            self, ctx: Context, mode: str, title: str, artist: str | None = None
        ) -> list[tuple[discord.PartialEmoji, str]]: ...

    async def _taste_artists(self, username: str) -> dict[str, tuple[str, int]]:
        try:
            response = await self.bot.lfm_get(
                {
                    "method": "user.gettopartists",
                    "user": username,
                    "period": "overall",
                    "limit": 100,
                }
            )
        except aiohttp.ClientResponseError as error:
            if error.status in (400, 404):
                raise commands.BadArgument(
                    "Check the Last.fm username and profile visibility."
                ) from None
            raise commands.BadArgument("Last.fm is unavailable right now.") from None
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise commands.BadArgument("Last.fm is unavailable right now.") from None
        artists = {}
        for item in (response.get("topartists") or {}).get("artist") or []:
            name = str(item.get("name") or "").strip()
            count = str(item.get("playcount") or "")
            if name and count.isdecimal() and int(count) > 0:
                artists[name.casefold()] = (name, int(count))
        if not artists:
            raise commands.BadArgument(
                f"No public listening history found for **{label(username)}**."
            )
        return artists

    @commands.hybrid_command(name="taste")
    @app_commands.describe(user="Discord user to compare your Last.fm taste with.")
    async def taste(
        self,
        ctx: Context,
        user: discord.User | None = None,
        *,
        username: str | None = commands.param(
            default=None, description="Last.fm username or profile URL instead of a Discord user."
        ),
    ) -> None:
        """Compare your all-time top 100 Last.fm artists with another listener."""
        accounts = self.bot.db_cache.lastfm
        left = accounts.get(ctx.author.id)
        if not left:
            raise commands.BadArgument(
                "Connect your Last.fm account with `fish accounts` first."
            )
        if user and username or not (user or username):
            raise commands.BadArgument("Choose one Discord user or Last.fm username.")
        name_input = username or ""
        if target := user.id if user else _discord_user_id(name_input):
            right = accounts.get(target)
            if not right:
                raise commands.BadArgument(
                    "That user hasn't connected Last.fm with `fish accounts`."
                )
        else:
            match = re.fullmatch(
                r"(?:(?:https?://)?(?:www\.)?last\.fm/user/)?([\w-]{1,32})/?",
                name_input.strip(),
                re.I,
            )
            if not match:
                raise commands.BadArgument(
                    "Provide a Discord mention, Last.fm username or profile link."
                )
            right = match[1]
        if left.casefold() == right.casefold():
            raise commands.BadArgument(
                "Pick another listener to compare your taste with."
            )
        async with ctx.typing():
            a, b = await asyncio.gather(
                self._taste_artists(left), self._taste_artists(right)
            )
            # Cosine similarity on square-root plays: proportional listening, not account age.
            shared = a.keys() & b.keys()
            weights = {k: math.sqrt(a[k][1] * b[k][1]) for k in shared}
            score = sum(weights.values()) / math.sqrt(
                sum(v for _, v in a.values()) * sum(v for _, v in b.values())
            )
            rows = []
            for key in sorted(shared, key=lambda k: (-weights[k], k)):
                artist, plays = a[key]
                name = label(artist, 65)
                path = quote(artist, safe="")
                if len(path) <= 165:
                    name = f"[{name}](https://www.last.fm/music/{path})"
                rows.append(f"**{name}** · {plays:,} / {b[key][1]:,}")
            await Results(
                f"{label(left)} × {label(right)} · {score:.0%} match",
                rows,
                details=f"**{len(shared)}** shared artists · {label(left)} / {label(right)} plays",
            ).send(ctx)

    async def identify_message(self, interaction: discord.Interaction[Any], message: discord.Message) -> None:
        """Use only the selected message, with the same checks and cooldown as /shazam."""
        from utils import MediaConverter

        attachment = next((
            a for a in message.attachments
            if not a.content_type or a.content_type.startswith(("audio/", "video/"))
        ), None)
        url = next((e.video.url for e in message.embeds if e.video and e.video.url), None)
        url = url or next(iter(MediaConverter.message_links(message)), None)
        if not attachment and not url:
            interaction.command_failed = True
            await interaction.response.send_message("Select a message with audio or video.", ephemeral=True)
            return
        ctx = await self.bot.get_context(interaction)
        # Hybrid parsing only fills kwargs for interactions. Command.invoke also
        # needs the cog and context that the normal slash dispatcher supplies.
        ctx.args = [self, ctx]
        vars(interaction.namespace).update(attachment=attachment, media=None if attachment else url)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            await self.shazam.invoke(ctx)
        except commands.CommandError as error:
            interaction.command_failed = True
            await self.shazam.dispatch_error(ctx, error)

    @commands.hybrid_command(name="shazam", extras={"usage": "[media]"})
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(attachment="Audio or video clip to identify.")
    @commands.cooldown(1, 8, commands.BucketType.user)
    @commands.max_concurrency(2, per=commands.BucketType.default)
    async def shazam(
        self,
        ctx: Context,
        attachment: discord.Attachment | None = None,
        *,
        media: str | None = commands.param(
            default=None,
            description="Direct audio or video URL, attachment or reply to a clip",
        ),
    ) -> None:
        """Identify a song from a clip by sending its audio fingerprint to Shazam."""
        from aiohttp_retry import ExponentialRetry
        from shazamio import Shazam
        from shazamio.client import HTTPClient
        from shazamio.exceptions import RateLimited

        def windows(pcm: bytes) -> list[bytes]:
            """Find non-silent windows near the quarter, middle and three-quarter marks."""
            import io
            import wave

            import numpy as np

            rate = 16000
            samples = np.frombuffer(pcm, dtype="<i2")
            # Short clips need overlap but still need enough music per fingerprint.
            width = min(12 * rate, max(3 * rate, len(samples) * 2 // 3))
            step = rate // 4
            blocks = samples[: len(samples) // step * step].reshape(-1, step)
            power = np.einsum("ij,ij->i", blocks, blocks, dtype=np.float64) / step
            # Count audible quarter-seconds, allowing quiet recordings too.
            audible = power >= max(4**2, min(40**2, power.max() * 0.001))
            counts = np.concatenate(([0], audible.cumsum()))
            span = width // step
            active = counts[span:] - counts[:-span]
            candidates = np.flatnonzero(
                active >= max(8, min(span * 0.75, active.max()))
            )
            if not candidates.size:
                raise commands.BadArgument(
                    "I couldn't hear enough audio. Try a clip with clearer music."
                )

            selected: list[int] = []
            clips: list[bytes] = []
            for quarter in (1, 2, 3):
                ideal = (len(samples) * quarter // 4 - width // 2) / step
                if not candidates.size:
                    break
                nearest = int(candidates[np.argmin(abs(candidates - ideal))])
                start = min(nearest * step, len(samples) - width)
                candidates = candidates[
                    abs(candidates * step - start) >= max(rate, width // 6)
                ]
                part = samples[start : start + width]
                if any(
                    np.array_equal(part, samples[pos : pos + width]) for pos in selected
                ):
                    continue
                selected.append(start)
                peak = np.max(np.abs(part.astype(np.int32)))
                if 0 < peak < 8192:
                    part = (part * min(16.0, 24576 / float(peak))).astype("<i2")
                buffer = io.BytesIO()
                with wave.open(buffer, "wb") as stream:
                    stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                    stream.writeframes(part.tobytes())
                clips.append(buffer.getvalue())
            return clips

        rate_limited = False

        async def identify(client: Shazam, clip: bytes) -> dict[str, Any] | None:
            # One failed request shouldn't discard a match from another window.
            nonlocal rate_limited
            try:
                async with asyncio.timeout(6):
                    result = await client.recognize(clip)
            except RateLimited:
                rate_limited = True
                return None
            except Exception:
                return None
            track = result.get("track") if isinstance(result, dict) else None
            return track if isinstance(track, dict) else {}

        def song(track: dict[str, Any] | None) -> tuple[str, str] | None:
            if (
                not track
                or not isinstance(track.get("title"), str)
                or not track["title"].strip()
            ):
                return None
            return (
                track["title"].strip().casefold(),
                str(track.get("subtitle") or "").strip().casefold(),
            )

        async with ctx.typing():
            audio = await sample(ctx, media, attachment, audio=True)
            clips = await asyncio.to_thread(windows, audio)
            # ShazamIO defaults to up to 20 attempts per request. Never amplify
            # a throttle by retrying each fingerprint or sending a tiebreaker.
            async with (
                HTTPClient(retry_options=ExponentialRetry(attempts=1)) as http,
                Shazam(http_client=http) as client,
            ):
                results = await asyncio.gather(
                    *(identify(client, clip) for clip in clips[:2])
                )
                if not rate_limited and len(clips) > 2 and (
                    not song(results[0]) or song(results[0]) != song(results[1])
                ):
                    results.append(await identify(client, clips[2]))

            votes = [song(result) for result in results]
            matches = {
                key: result for key, result in zip(votes, results) if key and result
            }
            if not matches and rate_limited:
                raise commands.BadArgument(
                    "Shazam is rate limiting requests. Please try again shortly."
                )
            if not matches and None in results:
                raise commands.BadArgument(
                    "Shazam couldn't finish identifying that song. Please try again shortly."
                )
            if not matches:
                raise commands.BadArgument(
                    "No song matched. Try a longer clip with less background noise."
                )
            winner = max(matches, key=votes.count)
            if len(matches) > 1 and votes.count(winner) == 1:
                raise commands.BadArgument(
                    "I couldn't identify a single song. Try a shorter clip of the part you want."
                )
            track = matches[winner]
            title = track["title"].strip()
            artist = str(track.get("subtitle") or "").strip()
            query = quote(f"{artist} {title}".strip()[:180], safe="")
            url = (
                _lastfm_track_url(artist, title)
                if artist
                else f"https://www.last.fm/search/tracks?q={query}"
            )
            urls = dict(await self._external_links(ctx, "track", title, artist))
            image = str((track.get("images") or {}).get("coverart") or "")
            await Results(
                f"[{label(title)}]({url})",
                [],
                details=label(artist),
                links=(
                    (
                        "Spotify",
                        spotify,
                        urls.get(spotify) or f"https://open.spotify.com/search/{query}",
                    ),
                    (
                        "YouTube",
                        youtube,
                        urls.get(youtube)
                        or f"https://www.youtube.com/results?search_query={query}",
                    ),
                    (
                        "iTunes",
                        apple_music,
                        urls.get(apple_music)
                        or f"https://music.apple.com/us/search?term={query}",
                    ),
                ),
                image=(
                    image
                    if re.match(r"https://is\d+(?:-ssl)?\.mzstatic\.com/", image)
                    else ""
                ),
            ).send(ctx)
