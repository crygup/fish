"""Read the user's Letterboxd CSV export in memory, never extract or follow links."""

import asyncio
import csv
import io
import json
import re
import zipfile
import zlib
from collections import Counter

import discord
from discord.ext import commands

MAX_UPLOAD = 8 * 1024 * 1024
_MAX_DATA = 24 * 1024 * 1024
_FILES = {
    "profile",
    "watched",
    "diary",
    "reviews",
    "ratings",
    "watchlist",
    "following",
    "followers",
    "films",
    "comments",
    "lists",
    "likes/films",
    "likes/reviews",
    "likes/lists",
    "network/following",
    "network/followers",
}
_COLUMNS = {
    "Date",
    "Name",
    "Year",
    "Letterboxd URI",
    "Rating",
    "Rewatch",
    "Tags",
    "Watched Date",
    "Review",
    "Comment",
    "Username",
    "Date Joined",
    "Bio",
    "Favorite Films",
    "Favourite Films",
    "Position",
    "Description",
    "Notes",
    "URL",
    "Title",
    "List Name",
    "Owner",
}


def _rows(data, is_list):
    if b"\x00" in data or data.count(b"\n") > 150000 or data.count(b",") > 1500000:
        raise ValueError("Invalid CSV")
    reader = csv.reader(io.StringIO(data.decode("utf-8-sig"), newline=""), strict=True)
    fields = None
    for row in reader:
        if not row:
            continue
        if not fields or (is_list and row[0] == "Position"):
            if is_list and row[0].startswith("Letterboxd list export"):
                continue
            fields = [name.strip() for name in row]
            if len(fields) > 64 or not _COLUMNS.intersection(fields):
                raise ValueError("Invalid columns")
            continue
        if len(row) != len(fields):
            raise ValueError("Invalid row")
        entry = {
            name: value
            for name, value in zip(fields, row)
            if name in _COLUMNS and value
        }
        if entry:
            yield entry


def parse(data: bytes, username: str) -> dict:
    try:
        if len(data) > MAX_UPLOAD:
            raise ValueError
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            files = archive.infolist()
            if len(files) > 1000 or sum(f.file_size for f in files) > _MAX_DATA:
                raise ValueError
            result = {}
            count = 0
            for item in files:
                path = item.filename.lower()
                if not path.endswith(".csv") or item.is_dir():
                    continue
                path = re.sub(r"^letterboxd-[^/]+/", "", path[:-4])
                if path not in _FILES and not re.fullmatch(r"lists/[^/]{1,180}", path):
                    continue
                if path in result or item.compress_type not in (
                    zipfile.ZIP_STORED,
                    zipfile.ZIP_DEFLATED,
                ):
                    raise ValueError
                rows = []
                for entry in _rows(archive.read(item), path.startswith("lists/")):
                    count += 1
                    if count > 75000:
                        raise ValueError
                    rows.append(entry)
                result[path] = rows
            profile = result.get("profile", [])
            if len(profile) != 1 or len(result) < 2:
                raise ValueError
            if profile[0].get("Username", "").casefold() != username.casefold():
                raise commands.BadArgument(
                    "That export doesn't match your linked Letterboxd account."
                )
            return result
    except (
        ValueError,
        RuntimeError,
        zipfile.BadZipFile,
        csv.Error,
        zlib.error,
        EOFError,
    ):
        raise commands.BadArgument(
            "Use the original Letterboxd export ZIP (up to 8 MB)."
        ) from None


def _film(name, year=""):
    """Match public 'Title (year)' with CSV Name/Year, without conflating remakes."""
    name = " ".join(name.casefold().split())
    if match := re.search(r" \((\d{4})\)$", name):
        year = year or match[1]
        name = name[: match.start()]
    return name, str(year).strip()


def _uri(row):
    # Short codes are case-sensitive. These are identifiers, never fetch targets.
    return (row.get("Letterboxd URI") or row.get("URL") or "").strip().rstrip("/")


def _identity(section, row):
    if section == "profile":
        return "profile"
    if section in {"following", "followers"}:
        return (row.get("Username") or _uri(row) or row.get("Name", "")).casefold()
    if section.startswith("likes/"):
        return _uri(row) or tuple(sorted(row.items()))
    if section in {
        "watched",
        "watchlist",
        "ratings",
        "diary",
        "reviews",
    } or section.startswith("lists/"):
        key = _film(row.get("Name", ""), row.get("Year", ""))
        if section in {"diary", "reviews"}:
            return key, row.get("Watched Date") or row.get("Date", "")
        return key if key[0] else _uri(row) or tuple(sorted(row.items()))
    return tuple(sorted(row.items()))


def _merge_rows(section, stored, incoming):
    """Match each occurrence at most once per export (including same-day rewatches)."""
    rows = []
    aliases = {}
    for batch in (stored, incoming):
        seen = set()
        occurrences = Counter()
        for row in batch:
            key = _identity(section, row)
            uri = _uri(row)
            if uri and section in {"diary", "reviews"}:
                uri = (uri, key[1])
            if section in {"diary", "reviews"}:
                if (uri or tuple(sorted(row.items()))) in seen:
                    continue
                seen.add(uri or tuple(sorted(row.items())))
                occurrence = row.get("_occurrence", occurrences[key])
                occurrences[key] = occurrence + 1
                key = (key, occurrence)
            idx = (
                aliases.get(("uri", uri))
                if uri
                and section in {"diary", "reviews", "ratings", "watched", "watchlist"}
                else None
            )
            if idx is None:
                idx = aliases.get(key)
            if idx is None:
                idx = len(rows)
                rows.append(dict(row))
            else:
                for field, value in row.items():
                    rows[idx].setdefault(field, value)
            aliases[key] = idx
            if uri:
                aliases[("uri", uri)] = idx
    return rows


def _view(entry):
    return (
        _film(entry["title"], entry.get("year") or ""),
        (entry.get("watched") or "")[:10],
    )


def _supplement(section, rows, public):
    """Only add missing history. A ZIP must not undo newer public edits."""
    if section in {"diary", "reviews"}:
        matches = Counter(_view(entry) for _, entry in public.get(section, ()))
        occurrences = Counter()
        for row in rows:
            key = _identity(section, row)
            occurrence = row.get("_occurrence", occurrences[key])
            occurrences[key] = occurrence + 1
            if occurrence < matches[key]:
                continue
            # Keep the original ordinal after filtering: when reading this
            # supplement again, a public viewing must not hide a second watch.
            yield dict(row, _occurrence=occurrence) if occurrence else row
        return
    if section in {"watched", "ratings", "watchlist"}:
        known = {
            _film(title)
            for _, (title, rating) in public.get("films", ())
            if section != "ratings" or rating
        }
        if section == "watchlist":
            known.update(_film(title) for _, title in public.get("watchlist", ()))
    elif section in {"followers", "following"}:
        known = {name.casefold() for name, _ in public.get(section, ())}
    else:
        known = set()
    for row in rows:
        if _identity(section, row) not in known:
            yield row


def _merge(previous, incoming, public):
    result = dict(previous)
    added = {}
    for section, rows in incoming.items():
        key = section.removeprefix("network/")
        if key == "films":
            key = "watched"
        stored = result.get(key, [])
        rows = _merge_rows(key, [], rows)
        merged = _merge_rows(key, stored, _supplement(key, rows, public))
        if merged:
            result[key] = merged
        if len(merged) > len(stored):
            added[key] = added.get(key, 0) + len(merged) - len(stored)
    if result == previous:
        return None, {}
    encoded = json.dumps(result, ensure_ascii=False)
    if sum(map(len, result.values())) > 75000 or len(encoded.encode()) > _MAX_DATA:
        raise commands.BadArgument("That would exceed your Letterboxd import limit.")
    return encoded, added


async def store(pool, user_id, username, data):
    incoming = await asyncio.to_thread(parse, data, username)
    async with pool.acquire() as db, db.transaction():
        row = await db.fetchrow(
            """SELECT snapshot,imported FROM letterboxd_profiles
               WHERE user_id=$1 AND username=$2 FOR UPDATE""",
            user_id,
            username.casefold(),
        )
        if not row:
            raise commands.BadArgument(
                "Check your linked Letterboxd account and try again."
            )
        encoded, added = await asyncio.to_thread(
            _merge, row["imported"] or {}, incoming, row["snapshot"]
        )
        if encoded is not None:
            await db.execute(
                """UPDATE letterboxd_profiles SET imported=$2::text::jsonb, imported_at=now()
                   WHERE user_id=$1""",
                user_id,
                encoded,
            )
    return added


def _score(row):
    raw = row.get("Rating", "")
    return (
        int(float(raw) * 2) if re.fullmatch(r"[0-4](?:\.[05])?|5(?:\.0)?", raw) else 0
    )


def _viewing(row):
    score = _score(row)
    return {
        "title": row["Name"],
        "year": row.get("Year"),
        "url": "",
        "watched": row.get("Watched Date") or row.get("Date"),
        "rating": "★" * (score // 2) + "½" * (score % 2) or None,
        "rewatch": row.get("Rewatch") == "Yes",
    }


def _personal(public, imported, sections):
    """Build a throwaway DM view. Never insert private entries in a shared cache."""
    view = dict(public)
    if "films" in sections:
        films = {slug: list(item) for slug, item in public.get("films", [])}
        keys = {_film(title): slug for slug, (title, _) in films.items()}
        for section in ("watched", "ratings", "diary", "reviews"):
            for row in imported.get(section, ()):
                if not row.get("Name"):
                    continue
                key = _film(row["Name"], row.get("Year", ""))
                if key not in keys:
                    slug = f"private:{len(keys)}"
                    keys[key] = slug
                    films[slug] = [row["Name"], 0]
                record = films[keys[key]]
                if not record[1]:
                    record[1] = _score(row)
        view["films"] = list(films.items())
    if "watchlist" in sections:
        rows = list(public.get("watchlist", ()))
        rows.extend(
            (None, row["Name"])
            for row in _supplement("watchlist", imported.get("watchlist", ()), public)
            if row.get("Name")
        )
        view["watchlist"] = rows
    if "diary" in sections:
        diary = dict(public.get("diary", ()))
        reviews = dict(public.get("reviews", ()))
        for row in _supplement("diary", imported.get("diary", ()), public):
            if not row.get("Name"):
                continue
            diary[f"private:{len(diary)}"] = _viewing(row)
        missing = {_view(entry): k for k, entry in diary.items() if k not in reviews}
        for row in _supplement("reviews", imported.get("reviews", ()), public):
            key = missing.pop(_identity("reviews", row), None)
            if key is not None and row.get("Review"):
                reviews[key] = {"review": row["Review"]}
        view["diary"] = sorted(
            diary.items(), key=lambda item: item[1].get("watched") or "", reverse=True
        )
        view["reviews"] = list(reviews.items())
    if "reviews" in sections:
        # A review doesn't necessarily have a corresponding diary entry.
        reviews = list(public.get("reviews", ()))
        # Only resolve artwork for films already public on this profile.
        slugs = {_film(title): slug for slug, (title, _) in public.get("films", ())}
        for row in _supplement("reviews", imported.get("reviews", ()), public):
            if row.get("Name") and row.get("Review"):
                # Date is when the review was posted, not when the film was watched.
                entry = {
                    **_viewing(row),
                    "slug": slugs.get(_film(row["Name"], row.get("Year", ""))),
                    "watched": row.get("Watched Date"),
                    "review": row["Review"],
                }
                reviews.append((f"private:{len(reviews)}", entry))
        if len(reviews) > len(public.get("reviews", ())):
            view["reviews"] = reviews
    return view


def is_direct(ctx):
    # A user-installed app can also run in group DMs. Check for an actual 1:1 DM.
    return (
        isinstance(ctx.channel, discord.DMChannel)
        and ctx.channel.recipient == ctx.author
    )


async def personal(ctx, user, public, *sections):
    if not is_direct(ctx):
        return None
    imported = await ctx.bot.pool.fetchval(
        """SELECT imported FROM letterboxd_profiles
           WHERE user_id=$1 AND username=$2 AND imported IS NOT NULL""",
        ctx.author.id,
        user.casefold(),
    )
    if not imported:
        return None
    return await asyncio.to_thread(_personal, public or {}, imported, sections)
