"""Backward-compatible shim for mp_bot.clients.firefly."""
from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError

FireflyClient = AsyncFireflyClient

__all__ = ["AsyncFireflyClient", "FireflyClient", "FireflyError"]
