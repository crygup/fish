"""History helpers and endpoints for Fishie."""

from __future__ import annotations

import json

from fastapi import (
    APIRouter,
    Body,
    Cookie,
    HTTPException,
    Query,
)

from services.history.messages import set_message_tracking
from services.history.usernames import USERNAME_HISTORY, historical_discriminator
from services.privacy.deletions import (
    archive_badge_document,
    delete_account,
    delete_statuses,
    deletion,
    pending_status,
    restore,
)
from services.privacy.tracking import save_user_tracking
from services.privacy.visibility import (
    HISTORY_CATEGORIES,
    save_privacy,
    user_preferences,
)
from utils.network import refresh_discord_attachment_urls

from . import auth as api_auth
from . import state as api_state

router = APIRouter()


async def _history_access(user_id: int, session_id: str | None) -> tuple[bool, set[str]]:
    """Only a live session for the subject can bypass visibility preferences."""
    row = await api_state._check_pool().fetchrow(
        """
        SELECT EXISTS(SELECT FROM web_sessions WHERE user_id=$1
                      AND session_id_hash=$2 AND expires_at>now()) AS owner,
               coalesce(s.history_public, true) AS public,
               coalesce(s.tracking_enabled, true) AS tracking,
               s.history_visibility::text AS overrides, o.items
        FROM (VALUES ($1::bigint)) AS id(user_id)
        LEFT JOIN user_settings s USING (user_id)
        LEFT JOIN opted_out o USING (user_id)
        """,
        user_id,
        api_auth._session_hash(session_id) if session_id else None,
    )
    if row is None:
        return False, set()
    if row["owner"]:
        return True, set(HISTORY_CATEGORIES)
    overrides = json.loads(row["overrides"] or "{}")
    return False, {
        key for key in HISTORY_CATEGORIES
        if row["tracking"] and key not in (row["items"] or ())
        and overrides.get(key, row["public"])
    }


async def _history_visible_to(user_id: int, session_id: str | None, item: str) -> bool:
    owner, visible = await _history_access(user_id, session_id)
    if item not in visible:
        raise HTTPException(403, "This user's history is private")
    return owner


@router.get("/user/{user_id}/opted-out")
async def get_opted_out(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get the list of tracking methods this user has opted out of."""
    await api_auth._require_self(user_id, session_id)
    saved = await user_preferences(api_state._check_pool(), user_id)
    return {"items": saved["items"]}


@router.post("/user/{user_id}/opted-out")
async def set_opted_out(
    user_id: int,
    payload: dict = Body(...),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Set the opted-out tracking methods. Requires OAuth."""
    await api_auth._require_self(
        user_id, session_id, "You can only manage your own settings"
    )

    changes = payload.get("changes")
    if changes is not None and (
        not isinstance(changes, dict)
        or any(
            k not in api_state.VALID_OPTOUTS or not isinstance(v, bool)
            for k, v in changes.items()
        )
    ):
        raise HTTPException(
            400, "changes must map tracking categories to true or false"
        )
    if changes is None and (
        not isinstance(payload.get("items"), list)
        or any(not isinstance(i, str) for i in payload["items"])
    ):
        raise HTTPException(400, "Provide items or changes")
    if not api_state.bot_ref:
        raise HTTPException(503, "Bot not ready")
    if changes is None:
        # Legacy lists must not implicitly opt users into newer categories.
        disabled = set(payload["items"]) & api_state.VALID_OPTOUTS
        changes = {
            k: k not in disabled for k in api_state.VALID_OPTOUTS
            if k in disabled or k not in {"snipe", "voice", "reactions"}
        }
    return await save_user_tracking(api_state.bot_ref, user_id, changes)


@router.get("/user/{user_id}/privacy-settings")
async def get_user_privacy_settings(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get the authenticated user's global tracking and history settings."""
    await api_auth._require_self(user_id, session_id)
    return await user_preferences(api_state._check_pool(), user_id)


@router.post("/user/{user_id}/message-tracking")
async def update_message_tracking(
    user_id: int,
    payload: dict = Body(...),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    # Keep consent separate from bulk tracking updates, just like the bot.
    await api_auth._require_self(user_id, session_id)
    enabled = payload.get("enabled")
    if not isinstance(enabled, bool):
        raise HTTPException(400, "Choose whether to enable message tracking.")
    bot = api_state.bot_ref
    if not bot:
        raise HTTPException(503, "Bot not ready")
    if not await set_message_tracking(bot, user_id, enabled=enabled):
        raise HTTPException(409, "Turn on activity tracking first.")
    return {"enabled": enabled}


@router.post("/user/{user_id}/privacy-settings")
async def set_user_privacy_settings(
    user_id: int,
    payload: dict = Body(...),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Update global tracking and saved-history visibility without deleting data."""
    await api_auth._require_self(user_id, session_id)
    fields = ("tracking_enabled", "history_public", "game_history_public")
    changes = payload.get("history_visibility", {})
    if (
        not isinstance(changes, dict)
        or any(k not in HISTORY_CATEGORIES or type(v) is not bool for k, v in changes.items())
        or any(key in payload and type(payload[key]) is not bool for key in fields)
        or payload.keys() - {*fields, "history_visibility"}
    ):
        raise HTTPException(400, "Invalid privacy settings")
    if not api_state.bot_ref:
        raise HTTPException(503, "Bot not ready")
    return await save_privacy(api_state.bot_ref, user_id, **payload)


@router.get("/guild/{guild_id}/icons")
async def get_guild_icons(
    guild_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(80, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get guild icon history."""
    await api_auth._require_guild_manager(guild_id, session_id)
    pool = api_state._check_pool()
    count = await pool.fetchval(
        "SELECT COUNT(*) FROM guild_icons WHERE guild_id = $1", guild_id
    )
    pages = max((count + per_page - 1) // per_page, 1)
    offset = (page - 1) * per_page
    rows = await pool.fetch(
        "SELECT icon_key, icon, created_at FROM guild_icons WHERE guild_id = $1 ORDER BY created_at DESC LIMIT $2 OFFSET $3",
        guild_id,
        per_page,
        offset,
    )
    urls = [r["icon"] for r in rows if r["icon"]]
    refreshed = await refresh_discord_attachment_urls(
        api_state.bot_ref, urls, deduplicate=True
    )
    url_map = dict(zip(urls, refreshed, strict=False))
    icons = [
        {
            "icon_key": r["icon_key"],
            "url": url_map.get(r["icon"], r["icon"]),
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]
    return {"items": icons, "total": count, "page": page, "pages": pages}


@router.get("/guild/{guild_id}/names")
async def get_guild_names(
    guild_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(80, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get guild name history."""
    await api_auth._require_guild_manager(guild_id, session_id)
    pool = api_state._check_pool()
    count = await pool.fetchval(
        "SELECT COUNT(*) FROM guild_name_logs WHERE guild_id = $1", guild_id
    )
    pages = max((count + per_page - 1) // per_page, 1)
    offset = (page - 1) * per_page
    rows = await pool.fetch(
        "SELECT id, name, created_at FROM guild_name_logs WHERE guild_id = $1 ORDER BY created_at DESC LIMIT $2 OFFSET $3",
        guild_id,
        per_page,
        offset,
    )
    names = [
        {"id": r["id"], "value": r["name"], "created_at": r["created_at"].isoformat()}
        for r in rows
    ]
    return {"items": names, "total": count, "page": page, "pages": pages}


@router.get("/user/{user_id}")
async def get_user_data(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    owner, visible = await _history_access(user_id, session_id)
    scopes = {
        "avatars": "avatar", "usernames": "username", "display_names": "display",
        "discrims": "discrim", "server_tags": "stag", "statuses": "status",
    }
    if not visible.intersection(scopes.values()):
        raise HTTPException(403, "This user's history is private")
    pool = api_state._check_pool()
    counts = await pool.fetchrow(
        """SELECT
               (SELECT COUNT(*) FROM avatars WHERE user_id = $1) AS avatars,
               (SELECT COUNT(*) FROM username_logs WHERE user_id = $1) AS usernames,
               (SELECT COUNT(*) FROM display_name_logs WHERE user_id = $1) AS display_names,
               (SELECT COUNT(*) FROM discrim_logs WHERE user_id = $1) AS discrims,
               (SELECT COUNT(*) FROM stag_logs WHERE user_id = $1 AND ($2 OR guild_id IS NULL
                   OR guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE NOT history_public))) AS server_tags,
               (SELECT COUNT(*) FROM user_status_intervals WHERE user_id = $1 AND ($2
                   OR guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE NOT history_public))) AS statuses""",
        user_id,
        owner,
    )
    if counts is None:
        raise HTTPException(503, "History unavailable")
    return {
        "user_id": user_id,
        "counts": {key: counts[key] for key, item in scopes.items() if item in visible},
    }


@router.get("/user/{user_id}/xp")
async def get_user_xp(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get XP and message count for a user. Requires OAuth."""
    await api_auth._require_self(user_id, session_id, "You can only view your own XP")
    pool = api_state._check_pool()
    row = await pool.fetchrow(
        "SELECT messages, xp FROM message_xp WHERE user_id = $1", user_id
    )
    if not row:
        return {"messages": 0, "xp": 0}
    return {"messages": row["messages"], "xp": row["xp"]}


@router.get("/usernames/{user_id}")
async def get_usernames(
    user_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    _, visible = await _history_access(user_id, session_id)
    if "username" not in visible:
        raise HTTPException(403, "This user's username history is private")
    pool = api_state._check_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            "SELECT COUNT(*) FROM username_logs WHERE user_id = $1", user_id
        )
        pages = max(1, (count + per_page - 1) // per_page)
        rows = await conn.fetch(
            USERNAME_HISTORY + " LIMIT $2 OFFSET $3",
            user_id,
            per_page,
            (page - 1) * per_page,
        )
    return {
        "items": [
            {
                "id": r["id"],
                "value": r["username"],
                "discriminator": historical_discriminator(r) if "discrim" in visible else None,
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
        "total": count,
        "page": page,
        "pages": pages,
    }


async def _name_history(user_id: int, page: int, per_page: int, *, discriminator: bool):
    column = "discrim" if discriminator else "display_name"
    pool = api_state._check_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            f"SELECT COUNT(*) FROM {column}_logs WHERE user_id = $1", user_id
        )
        pages = max(1, (count + per_page - 1) // per_page)
        rows = await conn.fetch(
            f"SELECT id, {column}, created_at FROM {column}_logs "
            "WHERE user_id = $1 ORDER BY created_at DESC LIMIT $2 OFFSET $3",
            user_id,
            per_page,
            (page - 1) * per_page,
        )
    return {
        "items": [
            {
                "id": r["id"],
                "value": r[column],
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
        "total": count,
        "page": page,
        "pages": pages,
    }


@router.get("/display-names/{user_id}")
async def get_display_names(
    user_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    await _history_visible_to(user_id, session_id, "display")
    return await _name_history(user_id, page, per_page, discriminator=False)


@router.get("/discrims/{user_id}")
async def get_discrims(
    user_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    await _history_visible_to(user_id, session_id, "discrim")
    return await _name_history(user_id, page, per_page, discriminator=True)


@router.get("/server-tags/{user_id}")
async def get_server_tags(
    user_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get server-tag history when the user permits public history lookup."""
    owner = await _history_visible_to(user_id, session_id, "stag")
    pool = api_state._check_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            """SELECT COUNT(*) FROM stag_logs WHERE user_id = $1 AND ($2 OR guild_id IS NULL
               OR guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE NOT history_public))""",
            user_id,
            owner,
        )
        pages = max(1, (count + per_page - 1) // per_page)
        rows = await conn.fetch(
            """
            SELECT id, tag, guild_id, guild_created_at, badge_url, created_at
            FROM stag_logs
            WHERE user_id = $1
              AND ($4 OR guild_id IS NULL OR guild_id NOT IN (
                  SELECT guild_id FROM guild_settings WHERE NOT history_public
              ))
            ORDER BY created_at DESC
            LIMIT $2 OFFSET $3
            """,
            user_id,
            per_page,
            (page - 1) * per_page,
            owner,
        )
    return {
        "items": [
            {
                "id": row["id"],
                "value": (
                    f"{row['tag'] or 'No server tag'}"
                    + (
                        f" • Server {row['guild_id']}"
                        if row["guild_id"] is not None
                        else ""
                    )
                ),
                "tag": row["tag"],
                "guild_id": (
                    str(row["guild_id"]) if row["guild_id"] is not None else None
                ),
                "guild_created_at": (
                    row["guild_created_at"].isoformat()
                    if row["guild_created_at"] is not None
                    else None
                ),
                "badge_url": row["badge_url"],
                "created_at": row["created_at"].isoformat(),
            }
            for row in rows
        ],
        "total": count,
        "page": page,
        "pages": pages,
    }


@router.get("/statuses/{user_id}")
async def get_status_history(
    user_id: int,
    page: int = Query(1, ge=1),
    per_page: int = Query(100, ge=1, le=100),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Get presence history when the user permits public history lookup."""
    owner = await _history_visible_to(user_id, session_id, "status")
    pool = api_state._check_pool()
    async with pool.acquire() as conn:
        count = await conn.fetchval(
            """SELECT COUNT(*) FROM user_status_intervals WHERE user_id = $1 AND ($2
               OR guild_id NOT IN (SELECT guild_id FROM guild_settings WHERE NOT history_public))""",
            user_id,
            owner,
        )
        pages = max(1, (count + per_page - 1) // per_page)
        rows = await conn.fetch(
            """
            SELECT id, guild_id, status, started_at, ended_at
            FROM user_status_intervals
            WHERE user_id = $1
              AND ($4 OR guild_id NOT IN (
                  SELECT guild_id FROM guild_settings WHERE NOT history_public
              ))
            ORDER BY started_at DESC
            LIMIT $2 OFFSET $3
            """,
            user_id,
            per_page,
            (page - 1) * per_page,
            owner,
        )
    return {
        "items": [
            {
                "id": row["id"],
                "value": f"{row['status'].title()} • Server {row['guild_id']}",
                "status": row["status"],
                "guild_id": str(row["guild_id"]),
                "created_at": row["started_at"].isoformat(),
                "started_at": row["started_at"].isoformat(),
                "ended_at": (
                    row["ended_at"].isoformat() if row["ended_at"] is not None else None
                ),
            }
            for row in rows
        ],
        "total": count,
        "page": page,
        "pages": pages,
    }


@router.delete("/user/{user_id}")
async def delete_user_data(
    user_id: int,
    table: str = Query(None),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    await api_auth._require_self(
        user_id, session_id, "You can only delete your own data"
    )
    pool = api_state._check_pool()
    if table is None:
        if api_state.bot_ref is None:
            raise HTTPException(503, "Bot not ready")
        try:
            deleted = await delete_account(api_state.bot_ref, user_id)
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
    else:
        db_table = api_state.TABLE_MAP.get(table)
        if not db_table or table in api_state.GUILD_TABLES:
            raise HTTPException(400, "Invalid user history table")
        async with deletion(pool, user_id, bot=api_state.bot_ref) as conn:
            if db_table == "user_badges":
                await archive_badge_document(conn, user_id)
            if db_table == "user_status_history":
                deleted = await delete_statuses(conn, user_id)
            else:
                result = await conn.execute(f"DELETE FROM {db_table} WHERE user_id=$1", user_id)
                deleted = int(result.rsplit(" ", 1)[-1])
    return {"user_id": str(user_id), "deleted_rows": deleted, "restore_days": 31}


@router.get("/user/{user_id}/pending-deletions")
async def user_pending_deletions(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    await api_auth._require_self(
        user_id, session_id, "You can only view your own pending deletions"
    )
    return await pending_status(api_state._check_pool(), user_id)


@router.post("/user/{user_id}/restore")
async def restore_user_data(
    user_id: int,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    await api_auth._require_self(
        user_id, session_id, "You can only restore your own data"
    )
    if api_state.bot_ref is None:
        raise HTTPException(503, "Bot not ready")
    result = await restore(api_state._check_pool(), user_id, bot=api_state.bot_ref)
    return result


@router.get("/resolve")
async def resolve_user(
    q: str = Query(..., min_length=2, max_length=64),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Resolve a single public profile, or the signed-in user's own profile."""
    q = q.strip().removeprefix("@").strip()
    if not q:
        raise HTTPException(400, "Enter a Discord ID or username.")
    if q.isdigit():
        if not q.isascii() or len(q) > 19 or not 0 < int(q) < 2**63:
            raise HTTPException(400, "Invalid Discord ID")
        return {"user_id": q}
    bot = api_state.bot_ref
    if not bot:
        raise HTTPException(503, "Bot not ready")
    guild_id = int(bot.config.get("ids", {}).get("guild_id", "0") or "0")
    guild = bot.get_guild(guild_id) if guild_id else None
    if not guild:
        raise HTTPException(400, "Username lookup unavailable. Try a Discord ID.")
    # Don't expose partial member searches or choose a random display-name match.
    name = q.casefold()
    cached = getattr(guild, "chunked", False) is True
    members = guild.members if cached else await guild.query_members(q, limit=5)
    member = next((m for m in members if m.name.casefold() == name), None)
    if member is None and (cached or len(members) < 5):
        matches = [m for m in members if (m.global_name or "").casefold() == name]
        if len(matches) == 1:
            member = matches[0]
    if member:
        _, visible = await _history_access(member.id, session_id)
        if visible:
            return {"user_id": str(member.id)}
    raise HTTPException(404, "No matching public profile. Try a Discord ID.")


@router.delete("/item/{table}/{user_id}")
async def delete_item(
    table: str,
    user_id: int,
    key: str = Query(...),
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
):
    """Delete a specific logged item. Requires OAuth."""
    me = await api_auth._verify_session(session_id)

    pool = api_state._check_pool()
    async with deletion(pool, user_id, scope="guild" if table in api_state.GUILD_TABLES else "user") as conn:
        db_table = api_state.TABLE_MAP.get(table)
        if not db_table:
            raise HTTPException(400, f"Invalid table: {table}")
        if table in api_state.GUILD_TABLES:
            if not api_state.bot_ref:
                raise HTTPException(503, "Bot not ready")
            guild = api_state.bot_ref.get_guild(user_id)
            if not guild:
                raise HTTPException(404, "Guild not found")
            member = guild.get_member(int(me["id"]))
            if not member or not member.guild_permissions.manage_guild:
                raise HTTPException(403, "You need Manage Server in this guild")
            if table == "guild_icons":
                result = await conn.execute(
                    f"DELETE FROM {db_table} WHERE guild_id = $1 AND icon_key = $2",
                    user_id,
                    key,
                )
            else:
                result = await conn.execute(
                    f"DELETE FROM {db_table} WHERE guild_id = $1 AND id = $2",
                    user_id,
                    int(key),
                )
        elif int(me["id"]) != user_id:
            raise HTTPException(403, "You can only delete your own data")
        elif table == "user_status_history":
            deleted = await delete_statuses(conn, user_id, int(key))
            return {"deleted": deleted > 0, "deleted_rows": deleted}
        elif table == "avatars":
            result = await conn.execute(
                f"DELETE FROM {db_table} WHERE user_id = $1 AND avatar_key = $2",
                user_id,
                key,
            )
        else:
            result = await conn.execute(
                f"DELETE FROM {db_table} WHERE user_id = $1 AND id = $2",
                user_id,
                int(key),
            )
    deleted = int(result.rsplit(" ", 1)[-1])
    return {"deleted": deleted > 0, "deleted_rows": deleted}
