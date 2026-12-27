"""Public helpers and endpoints for Fishie."""

from __future__ import annotations

import base64
import binascii
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import time
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from discord import app_commands
from discord.ext import commands
from fastapi import (
    APIRouter,
    Cookie,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
)
from pydantic import BaseModel, Field

from utils.network import (
    DISCORD_ATTACHMENT_HOSTS,
    validate_public_url,
)

from . import auth as api_auth
from . import state as api_state

if TYPE_CHECKING:
    from core import Fishie

router = APIRouter()


@router.get("/tracking-categories")
async def tracking_categories():
    from extensions.settings.logging import (
        SERVER_TRACKING_CATEGORY_LABELS,
        TRACKING_CATEGORY_LABELS,
    )
    from services.privacy.visibility import HISTORY_CATEGORIES

    def entries(labels):
        return [
            {
                "key": key,
                "label": label,
                "disabled": key == "discrim",
                "hint": (
                    "Disabling currency also disables commands that use Coins."
                    if key == "currency"
                    else ""
                ),
            }
            for key, label in labels.items()
        ]

    return {
        "history": [{"key": k, "label": v} for k, v in HISTORY_CATEGORIES.items()],
        "user": entries(TRACKING_CATEGORY_LABELS),
        "guild": entries(SERVER_TRACKING_CATEGORY_LABELS),
    }


def _slash_params(app: app_commands.Command) -> list[dict[str, Any]]:
    params = []
    for p in app.parameters:
        param: dict[str, Any] = {
            "name": p.display_name,
            "description": p.description,
            "required": "required" if p.required else "optional",
            "default": p.default if isinstance(p.default, (str, int, float, bool)) else None,
        }
        if p.choices:
            param["choices"] = [choice.name for choice in p.choices]
        if p.min_value is not None:
            param["min_value"] = p.min_value
        if p.max_value is not None:
            param["max_value"] = p.max_value
        params.append(param)
    return params


def _build_commands(bot: Fishie) -> list[dict[str, Any]]:
    from core.command_limits import command_limits
    from extensions.help import (
        _permission_label,
        _required_permissions,
        command_category,
    )

    from .command_docs import enrich_command, text_parameters

    # Inspect the registered app tree, not aliases or merely the hybrid class.
    registered_apps = [
        app
        for app in bot.tree.walk_commands()
        if isinstance(app, app_commands.Command)
    ]
    by_path = {app.qualified_name: app for app in registered_apps}
    wrapped_apps: dict[Any, list[app_commands.Command]] = {}
    for app in registered_apps:
        if (wrapped := getattr(app, "wrapped", None)) is not None:
            wrapped_apps.setdefault(wrapped, []).append(app)
    cmds = []
    shortcuts: dict[str, list[str]] = {}
    for c in bot.walk_commands():
        if target := c.extras.get("alias_for"):
            shortcuts.setdefault(target, []).extend([c.name, *c.aliases])
            continue
        if c.hidden or c.cog_name in ("Owner", "Jishaku"):
            continue
        if re.match(r"^effect(?:-\d+)?\s+", c.qualified_name.casefold()):
            continue
        apps = wrapped_apps.get(c, [])
        route = c.extras.get("slash_path")
        slash_usage = None
        if route in by_path:
            apps = [by_path[route]]
            slash_usage = c.extras.get("slash_usage") or f"/{route}"
        usage, params = text_parameters(c)
        # Media cards already list the text syntax under Text arguments.
        # Show the slash invocation (including its preset) in the usage line.
        if slash_usage:
            if usage and not any(p.get("syntax") == usage for p in params):
                params = [{"name": "arguments", "syntax": usage}]
            usage = slash_usage
        permissions = []
        for command in [c, *c.parents]:
            for permission in _required_permissions(command):
                label = _permission_label(permission)
                if label not in permissions:
                    permissions.append(label)
        cmds.append(
            {
                "name": c.qualified_name,
                "description": c.description or c.short_doc or "",
                "category": command_category(c),
                "usage": usage,
                "aliases": ", ".join(c.aliases),
                "params": params,
                "text_command": c.qualified_name,
                "rate_limits": command_limits(c),
                "slash_commands": [app.qualified_name for app in apps],
                "slash_rate_limits": [limit for app in apps for limit in command_limits(app)],
                "slash_params": [param for app in apps for param in _slash_params(app)],
                "permissions": permissions,
            }
        )
    known = {path for c in cmds for path in c["slash_commands"]}
    for app in registered_apps:
        if app.qualified_name in known or getattr(app, "wrapped", None) is not None:
            continue
        cmds.append(
            {
                "name": app.qualified_name,
                "description": app.description,
                "category": command_category(app),
                "usage": "",
                "aliases": "",
                "params": [],
                "text_command": None,
                "slash_commands": [app.qualified_name],
                "slash_rate_limits": command_limits(app),
                "slash_params": _slash_params(app),
                "permissions": [
                    _permission_label(name)
                    for name, enabled in (app.default_permissions or [])
                    if enabled
                ],
            }
        )
    for entry in cmds:
        if aliases := shortcuts.get(entry["name"]):
            names = entry["aliases"].split(", ") if entry["aliases"] else []
            entry["aliases"] = ", ".join(dict.fromkeys(names + aliases))
        enrich_command(entry)
    return sorted(cmds, key=lambda c: (c["category"], c["name"]))


@lru_cache(maxsize=1)
def _command_catalog(bot: Fishie, revision: int) -> tuple[int, bytes, bytes, str]:
    # Build once per bot revision, not once per HTTP request on the gateway loop.
    commands_data = _build_commands(bot)
    body = json.dumps({"commands": commands_data}, ensure_ascii=False, separators=(",", ":")).encode()
    etag = f'W/"{hashlib.sha256(body).hexdigest()}"'
    return len(commands_data), body, gzip.compress(body, compresslevel=5), etag


@router.get("/commands")
async def list_commands(request: Request) -> Response:
    bot = api_state.bot_ref
    if not bot or not bot.is_ready():
        raise HTTPException(503, "Bot not ready")
    _, body, compressed, etag = _command_catalog(bot, bot.reload_manager.version)
    headers = {"Cache-Control": "private, max-age=60", "ETag": etag, "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    if "gzip" in request.headers.get("accept-encoding", "").lower().replace(" ", "").split(","):
        headers["Content-Encoding"] = "gzip"
        body = compressed
    return Response(body, media_type="application/json", headers=headers)


_stats_cache: tuple[float, dict[str, Any]] | None = None


@router.get("/stats")
async def bot_stats():
    global _stats_cache
    if not api_state.bot_ref or not api_state.bot_ref.is_ready():
        raise HTTPException(503, "Bot not ready")
    now_monotonic = time.monotonic()
    if _stats_cache and now_monotonic - _stats_cache[0] < 300:
        return _stats_cache[1]
    import datetime

    async with api_state._stats_lock:
        now_monotonic = time.monotonic()
        if _stats_cache and now_monotonic - _stats_cache[0] < 300:
            return _stats_cache[1]
        pool = api_state._check_pool()
        async with pool.acquire() as conn:
            start = datetime.datetime.now(datetime.timezone.utc).replace(
                hour=0, minute=0, second=0, microsecond=0
            )
            rows = await conn.fetch(
                """
                SELECT 'avatars' AS name, COUNT(*) AS total,
                    COUNT(*) FILTER (WHERE created_at >= $1) AS today FROM avatars
                UNION ALL SELECT 'commands', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM command_logs
                UNION ALL SELECT 'usernames', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM username_logs
                UNION ALL SELECT 'discrims', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM discrim_logs
                UNION ALL SELECT 'nicknames', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM nickname_logs
                UNION ALL SELECT 'guild_names', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM guild_name_logs
                UNION ALL SELECT 'member_joins', COUNT(*),
                    COUNT(*) FILTER (WHERE time >= $1) FROM member_join_logs
                UNION ALL SELECT 'guild_icons', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM guild_icons
                UNION ALL SELECT 'guild_avatars', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM guild_avatars
                UNION ALL SELECT 'server_downloads', COUNT(*),
                    COUNT(*) FILTER (WHERE downloaded_at >= $1) FROM download_events
                UNION ALL SELECT 'reactions', COUNT(*),
                    COUNT(*) FILTER (WHERE created_at >= $1) FROM reaction_logs
                UNION ALL SELECT 'tracks', COUNT(*),
                    COUNT(*) FILTER (WHERE played_at >= $1) FROM voice_plays WHERE kind = 'track'
                UNION ALL SELECT 'sound_effects', COUNT(*),
                    COUNT(*) FILTER (WHERE played_at >= $1) FROM voice_plays WHERE kind = 'sound_effect'
                UNION ALL SELECT 'voice_sessions', COUNT(*),
                    COUNT(*) FILTER (WHERE joined_at >= $1) FROM voice_sessions
                UNION ALL SELECT 'voice_seconds',
                    COALESCE(SUM(EXTRACT(EPOCH FROM (ended - joined_at))), 0)::bigint,
                    COALESCE(SUM(EXTRACT(EPOCH FROM (ended - GREATEST(joined_at, $1))))
                        FILTER (WHERE ended > $1), 0)::bigint
                FROM (
                    SELECT joined_at, LEAST(left_at, now()) AS ended
                    FROM voice_sessions WHERE joined_at <= now()
                ) AS sessions
                """,
                start,
            )
        by_name = {row["name"]: row for row in rows}
        result = {
            "guilds": len(api_state.bot_ref.guilds),
            "users": sum(g.member_count or 0 for g in api_state.bot_ref.guilds),
            "commands": _command_catalog(api_state.bot_ref, api_state.bot_ref.reload_manager.version)[0],
            "uptime_seconds": (
                (
                    datetime.datetime.now().astimezone() - api_state.bot_ref.start_time
                ).total_seconds()
                if hasattr(api_state.bot_ref, "start_time")
                else 0
            ),
            "today": {name: row["today"] for name, row in by_name.items()},
            "totals": {name: row["total"] for name, row in by_name.items()},
        }
        _stats_cache = (now_monotonic, result)
        return result


def _require_website_origin(request: Request) -> None:
    """Require browser requests to originate from the Fishie website.

    CORS controls whether a browser can read a response; it does not prevent
    arbitrary clients from posting directly.  These public website endpoints
    therefore require the exact origin as an additional request boundary.
    """

    if request.headers.get("origin") not in api_state.WEB_ORIGINS:
        raise HTTPException(403, "This endpoint is available from the Fishie website")


def _normalise_spotify_query(value: str) -> str:
    return " ".join(value.casefold().split())


def _check_spotify_cover_rate(ip: str) -> None:
    now = time.monotonic()
    timestamps = [
        timestamp
        for timestamp in (api_state._spotify_cover_rate.get(ip) or [])
        if now - timestamp < api_state.SPOTIFY_COVER_RATE_WINDOW
    ]
    if len(timestamps) >= api_state.SPOTIFY_COVER_RATE_LIMIT:
        retry_after = max(
            1,
            int(api_state.SPOTIFY_COVER_RATE_WINDOW - (now - timestamps[0])) + 1,
        )
        raise HTTPException(
            429,
            "Too many cover lookups; please try again later",
            headers={"Retry-After": str(retry_after)},
        )
    timestamps.append(now)
    api_state._spotify_cover_rate[ip] = timestamps


@router.get("/spotify-cover")
async def spotify_cover(
    request: Request,
    artist: str = Query(..., min_length=1, max_length=200),
    track: str = Query(..., min_length=1, max_length=200),
):
    """Search Spotify for a track cover image. Falls back if Last.fm has no cover."""
    if not api_state.bot_ref:
        raise HTTPException(503, "Bot not ready")
    _require_website_origin(request)
    ip = _client_ip(request)
    _check_spotify_cover_rate(ip)
    sid = api_state.bot_ref.config["keys"]["spotify_id"]
    ss = api_state.bot_ref.config["keys"]["spotify_secret"]
    encoded = base64.b64encode(f"{sid}:{ss}".encode("ascii")).decode("ascii")
    cache_key = (_normalise_spotify_query(artist), _normalise_spotify_query(track))
    if cached := api_state._spotify_cover_cache.get(cache_key):
        return {"url": cached}
    if cache_key in api_state._spotify_cover_negative_cache:
        raise HTTPException(404, "No cover found")

    # Limit concurrent Spotify calls and avoid a token stampede when the
    # process starts with no cached client-credentials token.
    async with api_state._spotify_cover_semaphore:
        token = api_state.bot_ref.spotify_key
        if token is None:
            async with api_state._spotify_cover_token_lock:
                token = api_state.bot_ref.spotify_key
                if token is None:
                    async with api_state.bot_ref.session.post(
                        "https://accounts.spotify.com/api/token",
                        data={"grant_type": "client_credentials"},
                        headers={
                            "Authorization": f"Basic {encoded}",
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status != 200:
                            raise HTTPException(502, "Spotify auth failed")
                        token_data = await resp.json()
                    token = token_data.get("access_token")
                    if not isinstance(token, str) or not token:
                        raise HTTPException(502, "Spotify auth returned no token")
                    api_state.bot_ref.spotify_key = token
        headers = {"Authorization": f"Bearer {token}"}
        q = f"track:{track} artist:{artist}"
        async with api_state.bot_ref.session.get(
            "https://api.spotify.com/v1/search",
            params={"q": q, "type": "track", "limit": 1},
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status != 200:
                raise HTTPException(502, "Spotify search failed")
            data = await resp.json()
    items = data.get("tracks", {}).get("items", [])
    images = items[0].get("album", {}).get("images", []) if items else []
    cover_url = images[0].get("url") if images and isinstance(images[0], dict) else None
    if not isinstance(cover_url, str) or not cover_url:
        api_state._spotify_cover_negative_cache[cache_key] = True
        raise HTTPException(404, "No cover found")
    api_state._spotify_cover_cache[cache_key] = cover_url
    return {"url": cover_url}


class MessagePayload(BaseModel):
    name: str = Field(..., min_length=1, max_length=50)
    content: str = Field(..., min_length=1, max_length=2000)
    avatar_url: str | None = Field(None, max_length=2048)
    discord_id: str | None = Field(None, pattern=r"^[0-9]{1,20}$")


def _message_challenge_secret() -> bytes:
    if api_state.bot_ref is None:
        raise HTTPException(503, "Bot not ready")
    keys = api_state.bot_ref.config.get("keys", {})
    # Keep the challenge independent from the public media key when one is
    # configured, while allowing existing deployments to use their server
    # secret without a new environment variable.
    secret = (
        keys.get("message_challenge")
        or keys.get("message_challenge_secret")
        or api_auth._active_client_secret()
    )
    if not isinstance(secret, str) or not secret:
        raise HTTPException(503, "Message challenge is not configured")
    return secret.encode()


def _message_challenge(ip: str) -> str:
    issued = int(time.time())
    secret = _message_challenge_secret()
    payload = json.dumps(
        {
            "issued": issued,
            "nonce": secrets.token_urlsafe(24),
            "ip": hmac.new(secret, ip.encode(), hashlib.sha256).hexdigest(),
        },
        separators=(",", ":"),
        sort_keys=True,
    ).encode()
    encoded = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    signature = hmac.new(secret, encoded.encode(), hashlib.sha256).hexdigest()
    return f"{encoded}.{signature}"


def _verify_message_challenge(
    supplied: str | None,
    cookie: str | None,
    ip: str,
) -> str:
    if not supplied or not cookie or not hmac.compare_digest(supplied, cookie):
        raise HTTPException(403, "Missing or invalid message challenge")
    try:
        encoded, signature = supplied.split(".", 1)
        secret = _message_challenge_secret()
        expected = hmac.new(secret, encoded.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise ValueError("invalid signature")
        padding = "=" * (-len(encoded) % 4)
        payload = json.loads(base64.urlsafe_b64decode(encoded + padding))
        issued = int(payload["issued"])
        ip_digest = str(payload["ip"])
    except (
        binascii.Error,
        KeyError,
        TypeError,
        ValueError,
        json.JSONDecodeError,
    ):
        raise HTTPException(403, "Missing or invalid message challenge")
    if abs(time.time() - issued) > api_state.MESSAGE_CHALLENGE_MAX_AGE:
        raise HTTPException(403, "Message challenge expired")
    expected_ip = hmac.new(secret, ip.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(ip_digest, expected_ip):
        raise HTTPException(403, "Message challenge does not match this client")
    token_hash = hashlib.sha256(supplied.encode()).hexdigest()
    if token_hash in api_state._message_used_challenges:
        raise HTTPException(403, "Message challenge has already been used")
    return token_hash


async def _consume_message_challenge(token_hash: str, ip: str) -> None:
    now = time.monotonic()
    async with api_state._message_rate_lock:
        if token_hash in api_state._message_used_challenges:
            raise HTTPException(403, "Message challenge has already been used")
        if ip in api_state._msg_rate_limit:
            raise HTTPException(
                429,
                "Please wait before sending another message",
                headers={"Retry-After": "60"},
            )
        while (
            api_state._message_global_requests
            and now - api_state._message_global_requests[0]
            >= api_state.MESSAGE_GLOBAL_RATE_WINDOW
        ):
            api_state._message_global_requests.popleft()
        if (
            len(api_state._message_global_requests)
            >= api_state.MESSAGE_GLOBAL_RATE_LIMIT
        ):
            retry_after = max(
                1,
                int(
                    api_state.MESSAGE_GLOBAL_RATE_WINDOW
                    - (now - api_state._message_global_requests[0])
                )
                + 1,
            )
            raise HTTPException(
                429,
                "Message service is busy; please try again later",
                headers={"Retry-After": str(retry_after)},
            )
        api_state._message_global_requests.append(now)
        api_state._msg_rate_limit[ip] = True
        api_state._message_used_challenges[token_hash] = True


def _sanitize_message_text(value: str) -> str:
    # Embeds normally do not ping, but explicitly neutralize every mention and
    # also send an empty allowed_mentions policy to the webhook as defense in
    # depth.
    return re.sub(
        r"@(everyone|here|&\d+|!?\d+)",
        lambda match: "@\u200b" + match.group(1),
        value,
        flags=re.IGNORECASE,
    )


def _client_ip(request: Request) -> str:
    remote = request.client.host if request.client else ""
    configured = os.environ.get("FISHIE_TRUSTED_PROXIES", "127.0.0.0/8,::1/128").split(
        ","
    )
    trusted_networks: list[ipaddress._BaseNetwork] = []
    for value in configured:
        value = value.strip()
        if not value:
            continue
        try:
            network = ipaddress.ip_network(value, strict=False)
        except ValueError:
            # A malformed proxy entry must never expand trust; ignore it and
            # fall back to the socket address below.
            continue
        # A catch-all proxy range would make spoofed forwarding headers
        # authoritative for every client, defeating the rate limits.
        if network.prefixlen == 0:
            continue
        trusted_networks.append(network)
    try:
        remote_ip = ipaddress.ip_address(remote)
        trusted = any(remote_ip in network for network in trusted_networks)
    except ValueError:
        trusted = False

    candidate = remote
    if trusted:
        candidate = (
            (
                request.headers.get("CF-Connecting-IP")
                or request.headers.get("X-Real-IP")
                or remote
            )
            .split(",")[0]
            .strip()
        )
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError as error:
        raise HTTPException(400, "Invalid client address") from error


@router.get("/send-message/challenge")
async def send_message_challenge(response: Response, request: Request):
    """Issue a short-lived, one-time token for the public website form."""

    _require_website_origin(request)
    ip = _client_ip(request)
    token = _message_challenge(ip)
    response.set_cookie(
        key=api_state.MESSAGE_CHALLENGE_COOKIE,
        value=token,
        max_age=api_state.MESSAGE_CHALLENGE_MAX_AGE,
        secure=True,
        httponly=True,
        samesite="strict",
        path="/",
    )
    response.headers["Cache-Control"] = "no-store"
    return {"token": token, "expires_in": api_state.MESSAGE_CHALLENGE_MAX_AGE}


@router.post("/send-message")
async def send_message(
    payload: MessagePayload,
    request: Request,
    session_id: str | None = Cookie(None, alias=api_state.SESSION_COOKIE),
    challenge: str | None = Header(None, alias="X-Fishie-Message-Challenge"),
    challenge_cookie: str | None = Cookie(
        None, alias=api_state.MESSAGE_CHALLENGE_COOKIE
    ),
):
    if not api_state.bot_ref:
        raise HTTPException(503, "Bot not ready")

    _require_website_origin(request)

    webhook_url = api_state.bot_ref.config["webhooks"].get("messages", "")
    if not webhook_url:
        raise HTTPException(500, "Webhook not configured")

    ip = _client_ip(request)

    if ip in api_state.bot_ref.cached_banned_ips:
        raise HTTPException(403, "You are banned from sending messages")

    challenge_hash = _verify_message_challenge(challenge, challenge_cookie, ip)
    await _consume_message_challenge(challenge_hash, ip)

    if payload.avatar_url:
        try:
            parsed_avatar = urlsplit(payload.avatar_url)
            hostname = (parsed_avatar.hostname or "").casefold().rstrip(".")
            if hostname not in DISCORD_ATTACHMENT_HOSTS:
                raise commands.BadArgument("Avatar URLs must use the Discord CDN")
            await validate_public_url(
                payload.avatar_url,
                allowed_hosts=DISCORD_ATTACHMENT_HOSTS,
                allow_http=False,
            )
        except (commands.CommandError, ValueError) as error:
            raise HTTPException(400, str(error)) from error
    if payload.discord_id:
        user = await api_auth._verify_session(session_id)
        if not hmac.compare_digest(str(user["id"]), payload.discord_id):
            raise HTTPException(403, "The Discord identity does not match your session")

    name = _sanitize_message_text(
        payload.name.replace("discord.com/api/webhooks", "[redacted]")
    )
    content = _sanitize_message_text(
        payload.content.replace("discord.com/api/webhooks", "[redacted]")
    )

    embed = {
        "author": (
            {"name": name, "icon_url": payload.avatar_url}
            if payload.avatar_url
            else {"name": name}
        ),
        "description": content,
        "footer": {
            "text": "Source: "
            + hmac.new(
                api_auth._active_client_secret().encode(),
                ip.encode(),
                hashlib.sha256,
            ).hexdigest()[:16]
        },
        "color": 0xFAA0C1,
    }
    if payload.discord_id:
        embed["footer"]["text"] += f" · ID: {payload.discord_id}"

    async with api_state.bot_ref.session.post(
        webhook_url,
        json={
            "embeds": [embed],
            "allowed_mentions": {"parse": []},
        },
        timeout=aiohttp.ClientTimeout(total=10),
    ) as resp:
        if resp.status not in (200, 204):
            raise HTTPException(502, "Message delivery failed")

    return {"ok": True}


@router.get("/ror2-items")
async def get_ror2_items():
    """Return all RoR2 items from the database."""
    pool = api_state._check_pool()
    rows = await pool.fetch("SELECT * FROM ror2_items ORDER BY name")
    items = []
    for r in rows:
        items.append(
            {
                "internal_name": r["internal_name"],
                "name": r["name"],
                "desc_short": r.get("desc_short", ""),
                "desc_full": r.get("desc_full", ""),
                "rarity": r.get("rarity", ""),
                "categories": r.get("categories", []),
                "achievement_locked": r.get("achievement_locked", ""),
                "stats": r.get("stats") or {},
                "lore": r.get("lore", ""),
                "corrupted_iname": r.get("corrupted_iname", ""),
                "extra": r.get("extra") or {},
            }
        )
    return {"items": items, "count": len(items)}
