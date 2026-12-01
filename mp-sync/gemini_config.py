"""Backward-compatible shim for mp_bot.clients.gemini."""
from mp_bot.clients.gemini import low_latency_config
from mp_bot.core.config import DEFAULT_GEMINI_MODEL

__all__ = ["DEFAULT_GEMINI_MODEL", "low_latency_config"]
