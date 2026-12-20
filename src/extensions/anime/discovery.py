from __future__ import annotations

import asyncio
import re
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from core import Cog
from utils.anilist import ANILIST_TEMPORARY_OUTAGE_MESSAGE
from utils.discovery import Results, label, lookup
from utils.recognition import sample

if TYPE_CHECKING:
    from extensions.context import Context

VOICE_QUERY = """
query ($search: String, $id: Int, $staffLink: Boolean!, $characterLink: Boolean!) {
  people: Page(perPage: 1) @skip(if: $characterLink) {
    staff(id: $id, search: $search, sort: SEARCH_MATCH) {
      id name { full native } languageV2 image { large }
      characterMedia(sort: POPULARITY_DESC, perPage: 50) {
        edges { characters { id name { full } } node { id title { english romaji } } }
      }
    }
  }
  roles: Page(perPage: 1) @skip(if: $staffLink) {
    characters(id: $id, search: $search, sort: SEARCH_MATCH) {
      id name { full native alternative } image { large }
      media(type: ANIME, perPage: 20, sort: POPULARITY_DESC) {
        nodes { isAdult }
        edges {
          voiceActors { id name { full } languageV2 }
          node { id title { english romaji } }
        }
      }
    }
  }
}
"""


def _title(node: dict[str, Any]) -> str:
    fields = node.get("title") or {}
    return label(fields.get("english") or fields.get("romaji") or "Unknown title", 95)


def _matches_name(entry: dict[str, Any], search: str) -> bool:
    names = entry.get("name") or {}
    full = names.get("full") or ""
    variants = [full, " ".join(reversed(full.split())), names.get("native")]
    variants.extend(names.get("alternative") or [])
    return any(name and name.casefold() == search.casefold() for name in variants)


def _voice_results(ctx: Context, data: dict[str, Any], search: str) -> Results:
    from . import _context_allows_adult_art, _is_adult_character

    people = (data.get("people") or {}).get("staff") or []
    characters = (data.get("roles") or {}).get("characters") or []
    staff = people[0] if people else {}
    character = characters[0] if characters else {}
    roles = {}
    for edge in (staff.get("characterMedia") or {}).get("edges") or []:
        show = edge.get("node")
        if not show:
            continue
        for role in edge.get("characters") or []:
            roles.setdefault(
                role["id"],
                f"[{label(role['name']['full'], 58)}](https://anilist.co/character/{role['id']}) · [{_title(show)}](https://anilist.co/anime/{show['id']})",
            )

    if character and (
        not roles
        or (_matches_name(character, search) and not _matches_name(staff, search))
    ):
        actors = {}
        series = ""
        for edge in (character.get("media") or {}).get("edges") or []:
            for actor in edge.get("voiceActors") or []:
                if not series and (show := edge.get("node")):
                    series = f"[{_title(show)}](https://anilist.co/anime/{show['id']})"
                language = label(actor.get("languageV2") or "Unknown language")
                actors.setdefault(
                    actor["id"],
                    f"[{label(actor['name']['full'])}](https://anilist.co/staff/{actor['id']}) · {language}",
                )
        if not actors:
            raise commands.BadArgument(
                "AniList has no voice actors listed for that character."
            )
        profile, kind, rows, info = character, "character", actors, series
    elif roles:
        profile, kind, rows, info = (
            staff,
            "staff",
            roles,
            label(staff.get("languageV2")),
        )
    else:
        raise commands.BadArgument(
            "No voice credits found. Try a full character or actor name, or an AniList link."
        )

    name = profile["name"]
    portrait = (profile.get("image") or {}).get("large")
    if (
        kind == "character"
        and _is_adult_character(profile)
        and not _context_allows_adult_art(ctx)
    ):
        portrait = None
    return Results(
        f"[{label(name['full'])}](https://anilist.co/{kind}/{profile['id']})",
        list(rows.values()),
        details=" · ".join(filter(None, (label(name.get("native")), info))),
        thumbnail=portrait or "",
        footer="AniList",
        per_page=7,
    )


class AnimeDiscovery(Cog):
    if TYPE_CHECKING:

        async def _anilist_request(
            self, query: str, variables: dict[str, Any], access_token: str | None = None
        ) -> tuple[int, Any]: ...

    async def _discovery_data(
        self, query: str, variables: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            async with asyncio.timeout(10):
                status, payload = await self._anilist_request(query, variables)
        except TimeoutError:
            raise commands.BadArgument(ANILIST_TEMPORARY_OUTAGE_MESSAGE) from None
        if status == 429:
            raise commands.BadArgument(
                "AniList is rate limited. Try again in a minute."
            )
        if status not in (200, 404):
            raise commands.BadArgument(ANILIST_TEMPORARY_OUTAGE_MESSAGE)
        return (payload or {}).get("data") or {}

    @commands.hybrid_command(name="voiceactor", aliases=("va",))
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        search="Character or voice actor name, or an AniList character or staff link"
    )
    async def voiceactor(self, ctx: Context, *, search: str) -> None:
        """Find a character's voice actors or a voice actor's anime roles."""
        search = " ".join(search.split()).strip("<>")
        if not search:
            raise commands.BadArgument("Provide a character or voice actor name.")
        link = re.fullmatch(
            r"(?:https?://)?(?:www\.)?anilist\.co/(staff|character)/(\d{1,9})(?:[/?#].*)?",
            search,
            re.I,
        )
        kind = link[1].lower() if link else None
        # AniList treats an explicit null ID as a filter, so omit it for name searches.
        variables: dict[str, Any] = {"id": int(link[2])} if link else {"search": search}
        variables.update(staffLink=kind == "staff", characterLink=kind == "character")
        async with ctx.typing():
            data = await self._discovery_data(VOICE_QUERY, variables)
            await _voice_results(ctx, data, search).send(ctx)

    @commands.hybrid_command(name="trace", extras={"usage": "[media]"})
    @app_commands.allowed_installs(guilds=True, users=True)
    @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
    @app_commands.describe(
        attachment="Anime screenshot or short clip",
        media="Direct image or clip URL, or reply to a screenshot",
    )
    @commands.cooldown(1, 15, commands.BucketType.user)
    @commands.max_concurrency(1, per=commands.BucketType.default)
    async def trace(
        self,
        ctx: Context,
        attachment: discord.Attachment | None = None,
        *,
        media: str | None = None,
    ) -> None:
        """Find the anime, episode and timestamp of a screenshot using trace.moe."""
        async with ctx.typing():
            frame = await sample(ctx, media, attachment, audio=False)
            result = await lookup(
                ctx.session,
                "trace.moe",
                "https://api.trace.moe/search",
                method="POST",
                params={"anilistInfo": "", "cutBorders": "1"},
                headers={"Content-Type": "image/jpeg"},
                data=frame,
            )
            rows = []
            for hit in result.get("result") or []:
                info = hit.get("anilist")
                if (
                    not isinstance(info, dict)
                    or info.get("isAdult")
                    or not info.get("id")
                ):
                    continue
                episode = hit.get("episode")
                if isinstance(episode, list):
                    episode = "–".join(map(str, episode))
                minutes, seconds = divmod(int(hit.get("from") or 0), 60)
                score = float(hit.get("similarity") or 0)
                if score < 0.7:
                    continue
                suffix = f"Episode {label(episode)} · " if episode else ""
                rows.append(
                    f"**[{_title(info)}](https://anilist.co/anime/{info['id']})**\n-# {suffix}{minutes}:{seconds:02d} · {score:.1%} similarity"
                )
                if len(rows) == 3:
                    break
            if not rows:
                raise commands.BadArgument(
                    "No close match. Try a full, uncropped anime frame without subtitles."
                )
            await Results(
                "Closest anime scenes",
                rows,
                footer="trace.moe · Similarity is an estimate",
            ).send(ctx)
