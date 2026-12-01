"""Backward-compatible shim for mp_bot.services.categorizer."""
from mp_bot.services.categorizer import GeminiResult, categorize_pending_async

__all__ = ["GeminiResult", "categorize_pending_async"]
