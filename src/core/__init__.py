"""Public interface shared by the launcher and extensions."""

from .bot import BotInstance, Fishie, normalize_bot_instance
from .cog import Cog, is_operational_guild

__all__ = (
    "BotInstance",
    "Cog",
    "Fishie",
    "is_operational_guild",
    "normalize_bot_instance",
)
