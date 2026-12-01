"""Backward-compatible shim for mp_bot.core.config."""
from mp_bot.core.config import (
    DEFAULT_GEMINI_MODEL,
    Settings,
    parse_asset_account_map,
    resolve_asset_account_id,
)

__all__ = [
    "DEFAULT_GEMINI_MODEL",
    "Settings",
    "parse_asset_account_map",
    "resolve_asset_account_id",
]
