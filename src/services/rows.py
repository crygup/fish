from collections.abc import Mapping
from typing import Any


def row_value(row: Any, key: str, default: Any = None) -> Any:
    """Read a field from a mapping, database record, or object."""
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return getattr(row, key, default)
