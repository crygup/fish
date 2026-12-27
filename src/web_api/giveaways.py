"""Authenticated giveaway pages: member links do not grant dashboard access."""

from datetime import UTC, datetime
from typing import Annotated, Literal

from cachetools import TTLCache
from fastapi import APIRouter, Body, Cookie, Depends, HTTPException, Request

from services.giveaway_inputs import integer
from web_api import auth, state

router = APIRouter()
_writes = TTLCache(maxsize=10_000, ttl=30)


async def _viewer(
    request: Request, session: str | None = Cookie(None, alias=state.SESSION_COOKIE)
):
    user_id = int((await auth._verify_session(session))["id"])
    bot = state.bot_ref
    cog = bot.get_cog("Giveaways") if bot and bot.is_ready() else None
    service = getattr(cog, "service", None)
    if not service:
        raise HTTPException(503, "Giveaways are starting up.")
    if request.method == "POST":
        counter = _writes.setdefault(user_id, [0])
        counter[0] += 1
        if counter[0] > 30:
            raise HTTPException(429, "Please wait a moment before trying again.")
    try:
        yield service, user_id
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


Viewer = Annotated[tuple, Depends(_viewer)]


def _member(viewer, guild_id):
    service, uid = viewer
    guild = service.bot.get_guild(guild_id)
    member = guild.get_member(uid) if guild and not guild.unavailable else None
    if not member:
        raise HTTPException(404, "Giveaway not found.")
    return member


async def _participant(viewer, giveaway_id):
    service, _ = viewer
    try:
        row = await service.store.get(None, integer(giveaway_id, "giveaway ID", 1))
        member = _member(viewer, row["guild_id"])
        if not service.visible(member, row):
            raise ValueError
        if row["status"] == "scheduled":
            await service.require_host(member)
    except ValueError:
        raise HTTPException(404, "Giveaway not found.") from None
    return member, row["id"]


def _ids(values):
    """Only Discord snowflakes need string conversion in nested settings."""
    result = dict(values)
    for key, value in values.items():
        if key.endswith("_id") and value is not None:
            result[key] = str(value)
        elif key in ("required_roles", "excluded_roles"):
            result[key] = list(map(str, value or ()))
        elif key == "config":
            result[key] = _ids(value)
    return result


def _present(member, row):
    guild = member.guild
    channel = guild.get_channel(row["channel_id"])
    config = row["config"]
    role_ids = {
        *config.get("required_roles", []),
        *config.get("excluded_roles", []),
        *map(int, config.get("bonus_roles", {})),
        config.get("winner_role_id"),
        config.get("ping_role_id"),
    }

    def name(uid):
        user = guild.get_member(uid)
        return user.display_name if user else "Former member"

    data = _ids(
        {
            k: row[k]
            for k in (
                "guild_id",
                "channel_id",
                "message_id",
                "host_id",
                "prize",
                "description",
                "image_url",
                "starts_at",
                "ends_at",
                "status",
                "winner_count",
                "entry_count",
                "claim_until",
                "config",
                "reason",
                "entered",
                "entries",
            )
            if k in row
        }
    )
    data.update(
        id=str(row["id"]) if row.get("id") else None,
        guild_name=guild.name,
        channel_name=channel.name,
        host_name=name(row["host_id"]),
        winners=[
            {"id": str(uid), "name": name(uid), "claimed": uid in row["claimed"]}
            for uid in row["winners"]
        ],
        role_names={
            str(r): role.name for r in role_ids if r and (role := guild.get_role(r))
        },
        can_claim=bool(
            row["claim_until"]
            and row["claim_until"] > datetime.now(UTC)
            and member.id in row["winners"]
            and member.id not in row["claimed"]
        ),
        url=(
            f"https://discord.com/channels/{guild.id}/{channel.id}/{row['message_id']}"
            if row.get("message_id")
            else None
        ),
    )
    return data


async def _detail(viewer, giveaway_id, action=None):
    service, _ = viewer
    member, key = await _participant(viewer, giveaway_id)
    if action:
        await {"enter": service.enter, "leave": service.leave, "claim": service.claim}[
            action
        ](member, key)
    data = _present(member, await service.info(member, key))
    history = await service.store.history(member.guild.id, key)
    data["history"] = [
        {"action": event["action"], "at": event["created_at"]}
        for event in history
        if event["action"] not in ("entered", "left")
    ]
    return data


@router.get("/giveaways")
async def mine(viewer: Viewer):
    service, uid = viewer
    results = []
    for row in await service.store.mine(uid):
        try:
            member = _member(viewer, row["guild_id"])
        except HTTPException:
            continue
        if not service.visible(member, row):
            continue
        if row["status"] == "scheduled":
            try:
                await service.require_host(member)
            except ValueError:
                continue
        data = _present(member, row)
        data["entered"] = uid != row["host_id"]
        results.append(data)
    hosting = []
    for row in await service.store.host_roles():
        guild = service.bot.get_guild(row["guild_id"])
        member = guild.get_member(uid) if guild and not guild.unavailable else None
        if (
            member
            and not member.guild_permissions.manage_guild
            and member.get_role(row["host_role_id"])
        ):
            hosting.append({"id": str(guild.id), "name": guild.name})
    return {"giveaways": results, "hosting": hosting}


@router.get("/giveaways/{giveaway_id}")
async def detail(viewer: Viewer, giveaway_id: int):
    return await _detail(viewer, giveaway_id)


@router.post("/giveaways/{giveaway_id}/{action}")
async def participate(
    viewer: Viewer, giveaway_id: int, action: Literal["enter", "leave", "claim"]
):
    return await _detail(viewer, giveaway_id, action)


@router.get("/guild/{guild_id}/giveaways")
async def dashboard(viewer: Viewer, guild_id: int):
    service, _ = viewer
    host = _member(viewer, guild_id)
    settings = await service.settings(host)
    guild = host.guild
    rows = await service.listing(host, active=None, limit=100)
    templates = await service.templates(host)
    channels = []
    for channel in guild.text_channels:
        if all(
            (p := channel.permissions_for(m)).view_channel
            and p.send_messages
            and p.embed_links
            for m in (host, guild.me)
        ):
            channels.append({"id": str(channel.id), "name": channel.name})
    return {
        "giveaways": [_present(host, row) for row in rows],
        "can_manage": host.guild_permissions.manage_guild,
        "settings": _ids(settings),
        "templates": [{"name": k, "data": _ids(v)} for k, v in templates.items()],
        "channels": channels,
        "roles": [
            {"id": str(r.id), "name": r.name}
            for r in reversed(guild.roles)
            if not r.is_default()
        ],
    }


@router.post("/guild/{guild_id}/giveaways")
async def create(viewer: Viewer, guild_id: int, form: dict):
    service, _ = viewer
    host = _member(viewer, guild_id)
    return _present(host, await service.create(host, form))


@router.post("/guild/{guild_id}/giveaways/preview")
async def preview(viewer: Viewer, guild_id: int, form: dict):
    service, _ = viewer
    host = _member(viewer, guild_id)
    return _present(host, await service.preview(host, form))


@router.post("/guild/{guild_id}/giveaways/settings")
async def configure(viewer: Viewer, guild_id: int, form: dict):
    service, _ = viewer
    if not form.keys() <= {
        "channel_id",
        "host_role_id",
        "log_channel_id",
        "dm_winners",
        "claim_seconds",
    }:
        raise HTTPException(400, "Invalid giveaway setting.")
    return _ids(await service.configure(_member(viewer, guild_id), **form))


@router.post("/guild/{guild_id}/giveaways/templates")
async def template(viewer: Viewer, guild_id: int, form: dict):
    service, _ = viewer
    host = _member(viewer, guild_id)
    if form.get("delete") is True:
        await service.delete_template(host, form.get("name"))
    else:
        await service.save_template(host, form.get("name"), form.get("data"))
    return {"ok": True}


@router.post("/guild/{guild_id}/giveaways/{giveaway_id}/{action}")
async def manage(
    viewer: Viewer,
    guild_id: int,
    giveaway_id: int,
    action: Literal["end", "cancel", "reroll", "edit"],
    form: dict = Body(default_factory=dict),
):
    service, _ = viewer
    host = _member(viewer, guild_id)
    if action == "reroll":
        row = await service.reroll(host, giveaway_id, form.get("user_id"))
    elif action == "edit":
        row = await service.edit(host, giveaway_id, form)
    else:
        row = await (service.end if action == "end" else service.cancel)(
            host, giveaway_id
        )
    return _present(host, row)
