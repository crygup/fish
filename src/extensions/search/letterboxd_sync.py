"""Persist complete public sections per linked account, separate from private exports."""

import asyncio
import logging
import re
from datetime import UTC, date, datetime, timedelta

from bs4 import BeautifulSoup
from cachetools import TTLCache
from discord.ext import commands

from .letterboxd_stats import _MAX_PAGES, _SLUG, _USERNAME, Library, _grid

log = logging.getLogger(__name__)
_LOCKS = [asyncio.Lock() for _ in range(64)]
_LIMIT = asyncio.Semaphore(2)
_RECENT = ("films", "diary", "reviews")
_SECTIONS = (*_RECENT, "following", "followers", "watchlist")
_ALL = ("profile", *_SECTIONS)
_FRESH = timedelta(minutes=15)
_SECTION_FORMATS = {"diary": 2, "reviews": 2}
_BACKOFF = TTLCache(maxsize=512, ttl=180)
SPOILER_NOTICE = "This review may contain spoilers."


def review_date(entry):
    # Letterboxd supplies a calendar date for Watched/Rewatched, but a full
    # timestamp for Added. Old snapshots stored both in the same field.
    try:
        return date.fromisoformat(entry.get("watched") or "")
    except ValueError:
        return None


def by_watch_date(entries):
    # Sync needs the original posting order to recognize a new first page.
    return sorted(
        entries, key=lambda pair: review_date(pair[1]) or date.min, reverse=True
    )


def _review_text(row):
    body = row.select_one(".js-review-body") or row.select_one(
        ".body-text:not(.js-spoiler-container)"
    )
    if not body:
        raise ValueError("Missing review")
    text = body.get_text("\n", strip=True)
    if row.select_one(
        ".js-spoiler-container, [data-js-reveal-on-trigger='spoiler.reveal']"
    ) or body.has_attr("hidden"):
        # Never put unmasked spoiler text in the profile or diary preview.
        return {"review": SPOILER_NOTICE, "spoiler_review": text}
    return {"review": text}


def review_body(entry):
    """Old snapshots only stored Letterboxd's reveal prompt for spoilers."""
    text = entry.get("spoiler_review") or entry.get("review") or ""
    if text.startswith(SPOILER_NOTICE):
        return "", True
    return text, "spoiler_review" in entry


def _review_detail(body, user):
    dom = BeautifulSoup(body, "lxml")
    marker = dom.select_one('[data-object-id^="viewing:"]')
    review = dom.select_one("section.js-review")
    if (
        not dom.body
        or str(dom.body.get("data-owner")).casefold() != user
        or not marker
        or not review
    ):
        raise ValueError("Missing review details")
    poster = re.search(r'"image"\s*:\s*"(https://[^"]+)"', body)
    return marker["data-object-id"], _review_text(review), poster[1] if poster else None


async def review_detail(index, session, user, key, entry):
    """Fetch one public permalink, never a private export or a different rewatch."""
    slug = entry.get("slug")
    if not slug or not _SLUG.fullmatch(slug):
        return None
    match = re.fullmatch(
        rf"https://letterboxd\.com/{re.escape(user)}/(film/{re.escape(slug)}/(?:\d+/)?)",
        entry.get("url") or "",
        re.I,
    )
    if not match:
        return None
    try:
        viewing, text, poster = await index._read(
            session, user, match[1], _review_detail
        )
    except (commands.BadArgument, ValueError):
        return None
    if viewing != key:
        return None
    return text, poster


def _entries(dom, user, section):
    entries = {}
    selector = (
        "article.production-viewing" if section == "reviews" else "tr.diary-entry-row"
    )
    for row in dom.select(selector):
        review_link = (
            row.select_one(".col-review a[href]") if section == "reviewed" else None
        )
        if section == "reviewed" and not review_link:
            continue
        item = row.select_one("[data-item-slug]")
        key = str(row.get("data-object-id", ""))
        if not item or not key or not _SLUG.fullmatch(str(item["data-item-slug"])):
            raise ValueError("Invalid viewing")
        slug = str(item["data-item-slug"])
        day = row.select_one(".daydate[href]")
        stamp = row.select_one("time[datetime]")
        date = str(stamp["datetime"]) if stamp else None
        if day and (m := re.search(r"/(\d{4}/\d\d/\d\d)/", str(day["href"]))):
            date = m[1].replace("/", "-")
        rating = row.select_one(".rating, .inline-rating")
        link = row.select_one(".primaryname a[href]")
        permalink = review_link or link
        path = str(permalink["href"]) if permalink else ""
        if not re.fullmatch(
            rf"/{re.escape(user)}/film/{re.escape(slug)}/(?:\d+/)?", path, re.I
        ):
            path = f"/{user}/film/{slug}/"
        entry = {
            "slug": slug,
            "title": link.get_text(" ", strip=True)
            if link
            else item.get("data-item-name") or slug,
            "year": year.get_text(strip=True)
            if (year := row.select_one(".releasedate a"))
            else None,
            "url": "https://letterboxd.com" + path,
            "watched": date,
            "rating": rating.get_text(strip=True) if rating else None,
            "rewatch": bool(
                row.select_one(
                    ".col-rewatch:not(.icon-status-off) .icon-rewatch, "
                    ".col-rewatch.icon-status-on, .inline-rewatch"
                )
            ),
        }
        if section == "reviews":
            reactions = row.select_one(".content-reactions-strip")
            if reactions and re.search(r"\bRewatched\b", reactions.get_text(" ", strip=True), re.I):
                entry["rewatch"] = True
            entry.update(_review_text(row))
        entries[key] = entry
    return entries


def _page(section, body, user):
    if section == "films":
        films, total, pages = _grid(body, user)
        return {k: [v.title, v.rating] for k, v in films.items()}, total, pages
    dom = BeautifulSoup(body, "lxml")
    if section != "watchlist" and (
        not dom.body or str(dom.body.get("data-owner")).casefold() != user
    ):
        raise ValueError("Missing owner")
    pages = max(
        (int(a.text) for a in dom.select(".paginate-page") if a.text.isdigit()),
        default=1,
    )
    count = dom.select_one("h1.section-heading [title]")
    total = None
    if count and (match := re.search(r"[\d,]+", str(count["title"]))):
        total = int(match[0].replace(",", ""))
    if section in ("following", "followers"):
        rows = {}
        for link in dom.select(".member-table .person-summary a.name[href]"):
            name = str(link["href"]).strip("/")
            if _USERNAME.fullmatch(name):
                rows[name.lower()] = link.get_text(" ", strip=True)
    elif section == "watchlist":
        heading = dom.select_one(".section-heading")
        if heading and (
            match := re.search(
                r"([\d,]+)\s+(?:titles?|films?)", heading.get_text(" ", strip=True)
            )
        ):
            total = int(match[1].replace(",", ""))
        rows = {
            str(node["data-item-slug"]): node.get("data-item-full-display-name")
            or node.get("data-item-name")
            or node["data-item-slug"]
            for node in dom.select(".griditem [data-item-slug]")
            if _SLUG.fullmatch(str(node["data-item-slug"]))
        }
    else:
        rows = _entries(dom, user, section)
    if (
        not rows
        and section != "reviewed"
        and total != 0
        and not dom.select_one(".empty-message, .empty-state, .no-results")
    ):
        raise ValueError("No verifiable entries")
    return rows, total, pages


async def _section_page(index, session, user, section, page, *, cached=False):
    path = "diary/" if section == "reviewed" else f"{section}/"
    if page > 1:
        if section in ("diary", "reviews", "reviewed"):
            path += "films/"
        path += f"page/{page}/"
    read = index._read if cached else index._fetch
    return await read(
        session, user, path, lambda body, name: _page(section, body, name)
    )


async def public_review_batches(index, session, user):
    """Unlinked profiles: the diary is in watch order, the reviews feed isn't."""

    async def read_reviews(page):
        try:
            return await _section_page(
                index, session, user, "reviews", page, cached=True
            )
        except ValueError:
            raise commands.BadArgument(
                "Couldn't read that Letterboxd reviews page."
            ) from None

    first, total, _ = await read_reviews(1)
    reviews = dict(first)
    total = max(total or 0, len(reviews))
    seen = set()
    diary_page = 1
    review_page = 1
    # Page through the diary only as needed. Also advance through the review
    # feed so sparse diaries don't require scanning years of unreviewed films.
    while len(reviews) < total:
        if diary_page:
            try:
                diary, _, pages = await _section_page(
                    index, session, user, "reviewed", diary_page, cached=True
                )
            except ValueError:
                diary, pages = {}, 0
            batch = [
                (k, reviews.get(k, row)) for k, row in diary.items() if k not in seen
            ]
            if batch:
                seen.update(k for k, _ in batch)
                yield total, batch
                if len(seen) >= total:
                    return
            diary_page = diary_page + 1 if diary_page < pages else 0
        review_page += 1
        more, _, _ = await read_reviews(review_page)
        if not more or more.keys() <= reviews.keys():
            break
        reviews.update(more)
    # Undated reviews aren't in the diary. Include each viewing only once.
    remaining = by_watch_date((k, row) for k, row in reviews.items() if k not in seen)
    yield len(seen) + len(remaining), remaining


async def _section(index, session, user, section, old, expected=None):
    async def fetch(page):
        return await _section_page(index, session, user, section, page)

    if expected == 0:
        return []
    rows, total, pages = await fetch(1)
    if expected is not None:
        total = expected
    if total and rows:
        # Two-page networks sometimes show only a Next link, not page numbers.
        pages = max(pages, (total + len(rows) - 1) // len(rows))
    if not 1 <= pages <= _MAX_PAGES or (pages > 1 and not rows):
        raise ValueError("Incomplete pagination")
    # Keep order explicitly: PostgreSQL jsonb does not preserve object key order.
    if (
        old
        and total == len(old)
        and list(dict(old[: len(rows)]).items()) == list(rows.items())
    ):
        return old
    # A new viewing normally pushes the prior first page down by a few rows.
    # Reuse the tail only when both the count and the entire overlap agree.
    if old and total and 0 < (added := total - len(old)) < len(rows):
        first = [[key, value] for key, value in rows.items()]
        if first[added:] == old[: len(first) - added]:
            known = {key for key, _ in old}
            if all(key not in known for key, _ in first[:added]):
                return first[:added] + old
    for start in range(2, pages + 1, 3):
        batch = await asyncio.gather(
            *(fetch(n) for n in range(start, min(start + 3, pages + 1))),
            return_exceptions=True,
        )
        for page in batch:
            if isinstance(page, BaseException):
                raise page
            if not page[0] or rows.keys() & page[0].keys():
                raise ValueError("Missing or repeated page")
            rows.update(page[0])
    if total is not None and total != len(rows):
        raise ValueError(f"{section}: incomplete result {len(rows)}/{total}")
    return [[key, value] for key, value in rows.items()]


async def _collect(cog, session, username, old, sections):
    index = cog._film_index()
    result = {}
    profile = (
        await cog._public_profile(session, username) if "profile" in sections else None
    )
    if profile:
        fav, recent, avatar, stats, name, bio = profile
        result["profile"] = dict(
            favorites=fav, recent=recent, avatar=avatar, stats=stats, name=name, bio=bio
        )
    else:
        stats = {}

    async def load(key):
        value = str(stats.get(key, "")).replace(",", "")
        expected = (
            int(value)
            if value.isdigit() and key in ("following", "followers", "films")
            else None
        )
        try:
            result[key] = await _section(
                index, session, username, key, old.get(key), expected
            )
        except (commands.BadArgument, ValueError) as exc:
            log.info("Letterboxd %s sync skipped: %s", key, exc)

    sections = [key for key in sections if key != "profile"]
    for n in range(0, len(sections), 2):
        await asyncio.gather(*(load(k) for k in sections[n : n + 2]))
    return result


async def refresh(
    cog, user_id, username, *, manual=False, background=False, sections=_RECENT
):
    """Share only public data by username. Mutating commands require an exact link."""
    pool = cog.bot.pool
    user = username.casefold()
    if (manual or background) and user_id is None:
        raise ValueError("A full sync needs a linked account")
    async with _LOCKS[hash(user) % len(_LOCKS)]:
        row = await pool.fetchrow(
            """SELECT user_id,snapshot,checked_at,manual_at,synced_at,retry_at
               FROM letterboxd_profiles WHERE ($1::bigint IS NULL OR user_id=$1) AND username=$2
               ORDER BY checked_at DESC NULLS LAST,user_id LIMIT 1""",
            user_id,
            user,
        )
        if not row:
            if manual:
                raise commands.BadArgument(
                    "You can only refresh your own Letterboxd profile."
                )
            return None
        now = datetime.now(UTC)
        if manual and row["manual_at"]:
            eligible = row["manual_at"] + timedelta(days=1)
            if eligible > now:
                raise commands.BadArgument(
                    f"You can refresh again <t:{int(eligible.timestamp())}:R>."
                )
        if background and (not row["retry_at"] or row["retry_at"] > now):
            return None
        user_id = row["user_id"]
        old = row["snapshot"]
        # Older snapshots missed rewatch markers. Refresh affected sections
        # once, keeping the previous snapshot available on failure.
        current = old.copy()
        for section, version in _SECTION_FORMATS.items():
            if old.get(f"_{section}_format") != version:
                current.pop(section, None)
        # Old snapshots used one clock. Once a section is checked separately,
        # never let that extend the freshness of an unrelated section.
        checked = old.get("_checked")
        if checked is None:
            checked = {}
            for key in _ALL:
                stamp = (
                    row["checked_at"]
                    if key in (*_RECENT, "profile")
                    else row["synced_at"]
                )
                if key in old and stamp:
                    checked[key] = int(stamp.timestamp())
        full = manual or background
        if full:
            sections = _ALL
        else:
            sections = [
                key
                for key in sections
                if (user, key) not in _BACKOFF
                and (
                    key not in current or checked.get(key, 0) <= (now - _FRESH).timestamp()
                )
            ]
            if not sections:
                return old
        try:
            async with _LIMIT, asyncio.timeout(90):
                changes = await _collect(
                    cog, cog.bot.session, user, {} if full else current, sections
                )
        except TimeoutError:
            changes = {}
        for key in sections:
            if key in changes:
                _BACKOFF.pop((user, key), None)
            else:
                _BACKOFF[user, key] = True
        if not changes and not full:
            return old
        success = "films" in changes and "profile" in changes
        complete = full and success and all(key in changes for key in _SECTIONS)
        changed = {k: v for k, v in changes.items() if current.get(k) != v}
        clocks = {**checked, **dict.fromkeys(changes, int(now.timestamp()))}
        for section, version in _SECTION_FORMATS.items():
            if section in changed:
                changed[f"_{section}_format"] = version
        if "profile" not in changes and changed.keys() & {"diary", "films"}:
            clocks.pop("profile", None)
        # A partial scrape may replace verified sections only. Retry independently
        # of Discord; never hold a DB transaction open while contacting Letterboxd.
        status = await pool.execute(
            """UPDATE letterboxd_profiles SET
                snapshot=CASE WHEN $3::jsonb='{}'::jsonb THEN snapshot ELSE snapshot || $3 END,
                checked_at=CASE WHEN $4 THEN now() ELSE checked_at END,
                synced_at=CASE WHEN $5 THEN now() ELSE synced_at END,
                manual_at=CASE WHEN $6 THEN now() ELSE manual_at END,
                retry_at=CASE WHEN $5 THEN NULL WHEN $7 THEN now()+interval '6 hours' ELSE retry_at END
               WHERE user_id=$1 AND username=$2""",
            user_id,
            user,
            {**changed, "_checked": clocks} if changes else {},
            bool(changes),
            complete,
            manual and success,
            full,
        )
        if status != "UPDATE 1":
            if manual:
                raise commands.BadArgument("Your Letterboxd link changed. Try again.")
            return None
        if changed or manual:
            index = cog._film_index()
            if manual or "films" in changed:
                index._invalidate(user)
            if "films" in changes:
                index.libraries[user] = Library.from_snapshot(changes)
            cog._clear_letterboxd_cache(user, set(_ALL if manual else changed))
        if manual:
            if not success:
                raise commands.BadArgument(
                    "Refresh incomplete. I kept the previous data where needed."
                )
            return complete
        return old | changed | {"_checked": clocks}


async def sync_pending(cog):
    row = await cog.bot.pool.fetchrow(
        """SELECT user_id,username FROM letterboxd_profiles
           WHERE retry_at<=now() ORDER BY retry_at,user_id LIMIT 1"""
    )
    if row:
        await refresh(cog, row["user_id"], row["username"], background=True)
