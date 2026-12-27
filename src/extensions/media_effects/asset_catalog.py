from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any


def catalog_entries(
    catalog: Path, root: Path, key: str, label: str, extensions: frozenset[str]
) -> Iterator[tuple[dict[str, Any], Path]]:
    try:
        payload = json.loads(catalog.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError(
            f"The bundled {label} catalog could not be loaded."
        ) from error

    entries = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise RuntimeError(f"The bundled {label} catalog is invalid.")

    root = root.resolve()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        path = (root / str(entry.get("path") or "")).resolve()
        if (
            path.is_relative_to(root)
            and path.is_file()
            and path.suffix.casefold() in extensions
        ):
            yield entry, path
