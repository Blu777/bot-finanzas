"""Dependency-injection container stored in Application.bot_data."""
from __future__ import annotations

from dataclasses import dataclass

from telegram.ext import ContextTypes

from mp_bot.bot.security import PendingStore, RateLimiter
from mp_bot.clients.firefly import AsyncFireflyClient
from mp_bot.clients.gemini import GeminiClient
from mp_bot.core.config import Settings
from mp_bot.services.sync import SyncService
from mp_bot.storage.ledger import Ledger

RUNTIME_KEY = "runtime"


@dataclass
class BotRuntime:
    settings: Settings
    firefly: AsyncFireflyClient
    ledger: Ledger
    sync: SyncService
    gemini: GeminiClient | None
    rate_limiter: RateLimiter
    pending_store: PendingStore


def get_runtime(context: ContextTypes.DEFAULT_TYPE) -> BotRuntime:
    runtime = context.application.bot_data.get(RUNTIME_KEY)
    if not isinstance(runtime, BotRuntime):
        raise RuntimeError("BotRuntime no inicializado en application.bot_data.")
    return runtime
