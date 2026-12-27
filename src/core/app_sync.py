"""Reconcile changes to Fishie's global Discord application command definitions."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from core.reload.live_code import InvalidChange
from utils.vars import USER_BADGES_PATH

if TYPE_CHECKING:
    from .bot import Fishie


def _write_digest(path: Path, digest: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    file = NamedTemporaryFile(dir=path.parent, prefix=path.name, delete=False)
    temporary = Path(file.name)
    try:
        with file:
            file.write(digest.encode("ascii"))
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _command_size(item: dict[str, Any]) -> int:
    """Discord counts each field's longest translation, not serialized JSON."""
    size = 0
    for key in ("name", "description", "value"):
        translations = item.get(key + "_localizations") or {}
        size += max(len(str(v)) for v in (item.get(key, ""), *translations.values()))
    for key in ("options", "choices"):
        children = item.get(key, ())
        if len(children) > 25:
            raise InvalidChange(f"{item['name']} has more than 25 {key}")
        size += sum(_command_size(child) for child in children)
    return size


async def _digest(tree: Any) -> str:
    # Match discord.py's global sync payload, including context menus.
    # Registration order is irrelevant, but argument/choice order is not.
    commands = tree.get_commands()
    if not commands:
        raise InvalidChange("empty app command tree")
    translator = tree.translator
    payload = [
        await command.get_translated_payload(tree, translator)
        if translator is not None
        else command.to_dict(tree)
        for command in commands
    ]
    for item in payload:
        if item["type"] == 1 and (size := _command_size(item)) > 8000:
            raise InvalidChange(
                f"/{item['name']} exceeds Discord's limit ({size}/8000 characters)"
            )
    payload.sort(key=lambda item: (item["type"], item["name"]))
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def sync_replacement(bot: Fishie, tree: Any, *, restore: bool = False) -> bool:
    """Keep the live registry unchanged until Discord accepts a new definition."""
    digest = await _digest(tree)
    if not restore and digest == await _digest(bot.tree):
        return False
    if (
        not bot.application_id
        or bot.is_legacy_bot
        or not bot._extensions
        or not set(bot._extensions).issubset(bot.extensions)
    ):
        raise InvalidChange("app command sync requires a complete, active bot")
    try:
        await tree.sync()
    except Exception as error:
        raise InvalidChange(
            f"Discord sync failed ({type(error).__name__}); check the command options and retry"
        ) from error
    try:
        _write_digest(
            USER_BADGES_PATH.parent / f".app-commands-{bot.application_id}.sha256",
            digest,
        )
    except OSError:
        # Discord already accepted it; keep local dispatch in agreement.
        bot.logger.warning("Could not save app command fingerprint after live sync")
    return True


async def sync_if_changed(bot: Fishie) -> bool:
    """Run after setup, never on a gateway reconnect or a partial extension load."""
    app_id = bot.application_id
    if not app_id or bot.is_legacy_bot:
        return False
    if not bot._extensions or not set(bot._extensions).issubset(bot.extensions):
        bot.logger.warning("Skipping app command sync: extension load incomplete")
        return False
    path = USER_BADGES_PATH.parent / f".app-commands-{app_id}.sha256"
    try:
        tree = bot.tree
        digest = await _digest(tree)
        try:
            previous = path.read_text(encoding="ascii").strip()
        except FileNotFoundError:
            # Do not overwrite Discord's existing registrations during setup.
            _write_digest(path, digest)
            return False
        if previous == digest:
            return False
        if len(previous) != 64 or any(c not in "0123456789abcdef" for c in previous):
            bot.logger.warning(
                "Skipping app command sync: invalid previous fingerprint"
            )
            return False
        await tree.sync()
        _write_digest(path, digest)
        bot.logger.info(
            "Synced global command tree (%s commands)", len(tree.get_commands())
        )
        return True
    except Exception as error:
        # Never advance the fingerprint on a failed sync. Retry next startup
        # without preventing text commands or the gateway from starting.
        bot.logger.warning("App command sync failed: %s", type(error).__name__)
        return False
