"""Install the current Fishie schema or update an existing database in place."""

from __future__ import annotations

import hashlib
import re
from typing import NamedTuple

import asyncpg
from asyncpg.pool import PoolConnectionProxy

from services.economy.catalogs import sync_shop_catalog
from utils.paths import REPOSITORY_ROOT

DATABASE = REPOSITORY_ROOT / "database"
SCHEMA_VERSION = 117
BASELINE = 97
LOCK_ID = 0x464953484945  # Same advisory lock as earlier Fishie releases.
# Digest of the previous release's verified ledger (baseline 92 through 97).
LEGACY_DIGEST = "c30b8c65b49cdd356990fcae1212bcbb1ea3c0c0cb76afb8cb287c96aa2cb8ba"

# Shop ownership references wallets, marriages reference rings, and presence
# triggers require settings. Privacy must run last to cover all feature tables.
FEATURES = (
    "accounts",
    "settings",
    "currency",
    "shop",
    "social",
    "games",
    "notifications",
    "mudae",
    "media",
    "moderation",
    "reference",
    "history",
    "giveaways",
    "privacy",
)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Upgrade(NamedTuple):
    version: int
    name: str
    sql: str


def _upgrades() -> list[Upgrade]:
    # Split on explicit section headers, never on semicolons inside functions.
    text = (DATABASE / "upgrades.sql").read_text(encoding="utf-8")
    intro, *sections = re.split(r"^-- upgrade: ", text, flags=re.MULTILINE)
    if any(line.strip() and not line.startswith("--") for line in intro.splitlines()):
        raise RuntimeError("SQL before the first upgrade header")
    upgrades = []
    for version, section in enumerate(sections, BASELINE + 1):
        header, _, sql = section.partition("\n")
        match = re.fullmatch(rf"{version} ([a-z0-9_]+)", header.strip())
        if not match or not re.sub(r"(?m)^\s*--.*$", "", sql).strip():
            raise RuntimeError(f"Expected upgrade {version} with a name and SQL")
        upgrades.append(Upgrade(version, match[1], sql.strip()))
    if BASELINE + len(upgrades) != SCHEMA_VERSION:
        raise RuntimeError("upgrades.sql does not match SCHEMA_VERSION")
    return upgrades


def _schema() -> str:
    return "\n".join(
        (DATABASE / f"{feature}.sql").read_text(encoding="utf-8")
        for feature in FEATURES
    )


async def _installed_version(
    connection: asyncpg.Connection | PoolConnectionProxy,
) -> int:
    if not await connection.fetchval("SELECT to_regclass('public.schema_migrations')"):
        return 0
    rows = await connection.fetch(
        "SELECT version, name, checksum FROM public.schema_migrations "
        "WHERE version >= 92 ORDER BY version"
    )
    if not rows or rows[-1]["version"] < BASELINE:
        raise RuntimeError(
            "Upgrade with the previous Fishie release through version 97 first"
        )
    if rows[-1]["version"] > SCHEMA_VERSION:
        raise RuntimeError("The database is newer than this Fishie release")

    version = rows[0]["version"]
    if version < BASELINE:
        legacy = [r for r in rows if r["version"] <= BASELINE]
        signature = "\n".join(
            f"{r['version']}:{r['name']}:{r['checksum']}" for r in legacy
        )
        if _digest(signature) != LEGACY_DIGEST:
            raise RuntimeError("Incomplete or modified legacy database history")
        version = BASELINE
        applied = rows[len(legacy) :]
    else:
        # A fresh installation starts directly at that release's snapshot.
        if rows[0]["name"] != "baseline":
            raise RuntimeError("Missing Fishie database baseline")
        if version == SCHEMA_VERSION and rows[0]["checksum"] != _digest(_schema()):
            raise RuntimeError("Schema changed without a version update")
        applied = rows[1:]

    if applied:
        upgrades = _upgrades()
        for row in applied:
            expected = upgrades[version - BASELINE]
            if tuple(row) != (expected.version, expected.name, _digest(expected.sql)):
                raise RuntimeError(f"Missing or modified upgrade {expected.version}")
            version = expected.version
    return version


async def check_database(connection: asyncpg.Connection | PoolConnectionProxy) -> None:
    """Bot startup is read-only. Only management commands may change schema."""
    version = await _installed_version(connection)
    if not version:
        raise RuntimeError("Database not initialized; run 'python src/manage.py setup'")
    if version != SCHEMA_VERSION:
        raise RuntimeError(
            "Database update required; run 'python src/manage.py update'"
        )


async def prepare_database(connection: asyncpg.Connection, *, setup: bool) -> list[str]:
    """Serialize setup and upgrades, including their version records, atomically."""
    async with connection.transaction():
        await connection.execute("SELECT pg_advisory_xact_lock($1)", LOCK_ID)
        await connection.execute("SET LOCAL search_path = public")
        version = await _installed_version(connection)
        upgrades = _upgrades()
        if not version:
            if not setup:
                raise RuntimeError(
                    "Run 'python src/manage.py setup' on an empty database"
                )
            if await connection.fetchval(
                "SELECT EXISTS (SELECT FROM pg_class WHERE relnamespace = 'public'::regnamespace)"
            ):
                raise RuntimeError(
                    "Refusing to initialize a nonempty, unversioned schema"
                )
            await connection.execute("""
                CREATE TABLE public.schema_migrations (
                    version integer PRIMARY KEY,
                    name text NOT NULL,
                    checksum text NOT NULL,
                    applied_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            pending = [Upgrade(SCHEMA_VERSION, "baseline", _schema())]
        else:
            pending = [item for item in upgrades if item.version > version]

        for item in pending:
            await connection.execute(item.sql)
            await connection.execute(
                "INSERT INTO public.schema_migrations(version, name, checksum) VALUES($1, $2, $3)",
                item.version,
                item.name,
                _digest(item.sql),
            )
        if pending:
            await sync_shop_catalog(connection)
        return [f"{item.version} {item.name}" for item in pending]
