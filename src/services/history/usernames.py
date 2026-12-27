"""Reconstruct legacy Discord tags from the retained history, without copying them."""

from __future__ import annotations

import re
from datetime import UTC, datetime

# The first observed Discord migration in our archive, and the start of
# automatic assignment. During the rollout accounts switched individually.
FIRST_MIGRATION = datetime(2023, 5, 19, tzinfo=UTC)
AUTO_MIGRATION = datetime(2024, 3, 4, tzinfo=UTC)

# The two old event listeners timestamped the same update separately, often
# with the discriminator a few hundred microseconds after the username.
USERNAME_HISTORY = """
    SELECT n.id, n.username, n.created_at,
           (SELECT d.discrim FROM discrim_logs d
             WHERE d.user_id = $1 AND d.created_at <= n.created_at + interval '1 millisecond'
             ORDER BY d.created_at DESC, d.id DESC LIMIT 1) AS discrim,
           (SELECT min(created_at) FROM discrim_logs WHERE user_id = $1) AS first_discrim_at
    FROM username_logs n
    WHERE n.user_id = $1
    ORDER BY n.created_at DESC, n.id DESC
"""


def historical_discriminator(row) -> str | None:
    """Four digits, **** for a missing legacy tag, or None for a modern name."""
    tag = (row["discrim"] or "").strip().removeprefix("#")
    when = row["created_at"]
    if tag in {"0", "0000"} or when >= AUTO_MIGRATION:
        return None
    if re.fullmatch(r"[0-9]{4}", tag):
        return tag
    first = row["first_discrim_at"]
    name = row["username"]
    if (
        when < FIRST_MIGRATION
        or (first is not None and when < first)
        or not re.fullmatch(r"[a-z0-9._]{2,32}", name)
        or ".." in name
    ):
        return "****"
    return None
