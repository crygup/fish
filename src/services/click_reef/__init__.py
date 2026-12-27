"""Click Reef, shared across every Discord game panel."""

from .engine import ReefError
from .service import ReefService

__all__ = ("ReefError", "ReefService")
