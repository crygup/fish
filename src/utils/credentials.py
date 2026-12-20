from __future__ import annotations

import hashlib
import hmac
import os
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "fernet:v1:"
KEY_ENV = "FISHIE_CREDENTIAL_KEY"
KEY_FILE_ENV = "FISHIE_CREDENTIAL_KEY_FILE"


def configured_secrets(config: object) -> set[str]:
    values: set[str] = set()
    pending = [config]
    while pending:
        item = pending.pop()
        if isinstance(item, str) and len(item) > 3:
            values.add(item)
        elif isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return values


def birthday_reward_subject(user_id: int) -> str:
    """Domain-separated identifier, never a reversible Discord ID."""
    return hmac.new(
        _credential_key().encode("ascii"),
        f"fishie:birthday-reward:{int(user_id)}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def _credential_key() -> str:
    if key := os.environ.get(KEY_ENV):
        return key
    if key_file := os.environ.get(KEY_FILE_ENV):
        try:
            key = Path(key_file).read_text(encoding="ascii").strip()
        except OSError as error:
            raise RuntimeError(
                f"Could not read the credential key file from {KEY_FILE_ENV}"
            ) from error
        if key:
            return key
    raise RuntimeError(
        f"{KEY_ENV} or {KEY_FILE_ENV} is required to store or use OAuth credentials."
    )


def _fernet() -> Fernet:
    key = _credential_key()
    try:
        return Fernet(key.encode("ascii"))
    except (ValueError, UnicodeEncodeError) as error:
        raise RuntimeError(
            "The configured credential key is not a valid Fernet key"
        ) from error


def validate_credential_key() -> None:
    _fernet()


def encrypt_credential(value: str) -> str:
    if not value or value.startswith(PREFIX):
        return value
    token = _fernet().encrypt(value.encode("utf-8")).decode("ascii")
    return PREFIX + token


def decrypt_credential(value: str | None) -> str | None:
    if value is None or not value.startswith(PREFIX):
        # Temporary compatibility for rows created before credential encryption.
        return value
    try:
        return (
            _fernet()
            .decrypt(value.removeprefix(PREFIX).encode("ascii"))
            .decode("utf-8")
        )
    except InvalidToken as error:
        raise RuntimeError("Stored credential could not be decrypted") from error


async def encrypt_logger_credentials(connection: Any) -> int:
    """Upgrade live and restorable webhook credentials together, once per URL."""
    encrypted: dict[str, str] = {}

    def protect(value: str) -> str:
        # A restore compares archived after_data with the live row. Preserve
        # equality across copies even though Fernet uses a fresh IV per call.
        if value not in encrypted:
            encrypted[value] = encrypt_credential(value)
        return encrypted[value]

    async with connection.transaction():
        rows = await connection.fetch(
            "SELECT guild_id, event, webhook_url FROM guild_log_channels "
            "WHERE webhook_url <> '' AND webhook_url NOT LIKE $1 FOR UPDATE",
            PREFIX + "%",
        )
        if rows:
            await connection.executemany(
                "UPDATE guild_log_channels SET webhook_url = $3 "
                "WHERE guild_id = $1 AND event = $2",
                [(r["guild_id"], r["event"], protect(r["webhook_url"])) for r in rows],
            )
        for column in ("before_data", "after_data"):
            archived = await connection.fetch(
                f"SELECT id, {column}->>'webhook_url' AS url FROM privacy_deleted_rows "
                "WHERE table_name = 'guild_log_channels' "
                f"AND {column}->>'webhook_url' <> '' "
                f"AND {column}->>'webhook_url' NOT LIKE $1 FOR UPDATE",
                PREFIX + "%",
            )
            if archived:
                await connection.executemany(
                    f"UPDATE privacy_deleted_rows SET {column} = "
                    f"jsonb_set({column}, '{{webhook_url}}', to_jsonb($2::text)) WHERE id = $1",
                    [(r["id"], protect(r["url"])) for r in archived],
                )
    return len(encrypted)
