"""Authorization guards, bounded rate limiting, and token/user/TTL-scoped PendingStore."""
from __future__ import annotations

import logging
import secrets
import time
from typing import Any

from telegram import Update

from mp_bot.domain.models import PendingAction

log = logging.getLogger(__name__)


class RateLimiter:
    """Per-(chat_id, user_id) monotonic rate limiter with automatic eviction."""

    def __init__(self, min_interval_s: float = 0.8, max_entries: int = 2048):
        self.min_interval_s = min_interval_s
        self.max_entries = max_entries
        self._last_seen: dict[tuple[int, int], float] = {}

    def check(self, chat_id: int, user_id: int) -> bool:
        now = time.monotonic()
        if len(self._last_seen) > self.max_entries:
            cutoff = now - max(60.0, self.min_interval_s * 10)
            self._last_seen = {k: v for k, v in self._last_seen.items() if v >= cutoff}
            if len(self._last_seen) > self.max_entries:
                oldest = sorted(self._last_seen.items(), key=lambda kv: kv[1])
                for k, _ in oldest[: len(self._last_seen) - self.max_entries]:
                    self._last_seen.pop(k, None)
        key = (chat_id, user_id)
        last = self._last_seen.get(key)
        if last is not None and now - last < self.min_interval_s:
            return False
        self._last_seen[key] = now
        return True


class PendingStore:
    """In-memory store for interactive inline confirmations bound to token, user_id, message_id & TTL."""

    def __init__(self, ttl_seconds: float = 600.0, max_items: int = 500):
        self.ttl_seconds = ttl_seconds
        self.max_items = max_items
        self._items: dict[str, PendingAction] = {}

    def _prune(self, now: float | None = None) -> None:
        ts = now if now is not None else time.monotonic()
        expired = [k for k, v in self._items.items() if ts - v.created_at > self.ttl_seconds]
        for k in expired:
            self._items.pop(k, None)
        if len(self._items) > self.max_items:
            oldest = sorted(self._items.items(), key=lambda kv: kv[1].created_at)
            for k, _ in oldest[: len(self._items) - self.max_items]:
                self._items.pop(k, None)

    def create(
        self,
        *,
        kind: str,
        chat_id: int,
        user_id: int,
        message_id: int,
        payload: dict[str, Any],
    ) -> PendingAction:
        now = time.monotonic()
        self._prune(now)
        token = secrets.token_hex(4)  # 8 hex chars: compact for Telegram's 64-byte callback_data
        action = PendingAction(
            token=token,
            kind=kind,
            chat_id=chat_id,
            user_id=user_id,
            message_id=message_id,
            created_at=now,
            payload=payload,
        )
        self._items[token] = action
        return action

    def get(
        self,
        token: str,
        *,
        chat_id: int,
        user_id: int,
        message_id: int | None = None,
        expected_kind: str | None = None,
        pop: bool = False,
    ) -> tuple[PendingAction | None, str]:
        """Validate token ownership, kind, message binding, in-flight lock, and TTL.

        Returns (action, error_reason). error_reason is '' on success.
        """
        now = time.monotonic()
        self._prune(now)
        action = self._items.get(token)
        if action is None:
            return None, "Sesion expirada. Manda el movimiento de nuevo."
        if expected_kind is not None and action.kind != expected_kind:
            return None, "Accion invalida para esta sesion."
        if action.chat_id != chat_id or action.user_id != user_id:
            return None, "Solo quien creo esta accion puede confirmarla o editarla."
        if message_id is not None and action.message_id != 0 and action.message_id != message_id:
            return None, "Esta botonera ya no corresponde a la sesion activa."
        if action.in_flight:
            return None, "Accion ya en curso, espera un instante."
        if pop:
            self._items.pop(token, None)
        return action, ""

    def set_message_id(self, token: str, message_id: int) -> None:
        action = self._items.get(token)
        if action is not None:
            action.message_id = message_id

    def delete(self, token: str) -> None:
        self._items.pop(token, None)

    def clear_editing_for(self, *, chat_id: int, user_id: int) -> None:
        for action in self._items.values():
            if action.chat_id == chat_id and action.user_id == user_id:
                action.editing_field = ""

    def find_editing_amount(self, *, chat_id: int, user_id: int) -> PendingAction | None:
        self._prune()
        for action in reversed(list(self._items.values())):
            if (
                action.chat_id == chat_id
                and action.user_id == user_id
                and action.editing_field == "amount"
            ):
                return action
        return None


def is_allowed(update: Update, allowed_chats: frozenset[int]) -> bool:
    chat_id = update.effective_chat.id if update.effective_chat else None
    if not allowed_chats or chat_id is None:
        return False
    return chat_id in allowed_chats


async def guard_message(
    update: Update,
    *,
    allowed_chats: frozenset[int],
    rate_limiter: RateLimiter,
) -> bool:
    chat = update.effective_chat
    user = update.effective_user
    if not is_allowed(update, allowed_chats):
        if chat and not rate_limiter.check(chat.id, user.id if user else 0):
            return False
        log.warning("Chat no autorizado: %s", chat.id if chat else "?")
        if update.message:
            await update.message.reply_text("Chat no autorizado.")
        return False
    if chat and not rate_limiter.check(chat.id, user.id if user else 0):
        if update.message:
            await update.message.reply_text("Muchos mensajes seguidos, espera un momento.")
        return False
    return True


async def guard_callback(
    update: Update,
    *,
    allowed_chats: frozenset[int],
    rate_limiter: RateLimiter,
) -> bool:
    query = update.callback_query
    if query is None:
        return False
    chat = update.effective_chat
    user = update.effective_user
    if not is_allowed(update, allowed_chats):
        if chat and not rate_limiter.check(chat.id, user.id if user else 0):
            return False
        log.warning("Callback de chat no autorizado: %s", chat.id if chat else "?")
        await query.answer("Chat no autorizado.", show_alert=True)
        return False
    if chat and not rate_limiter.check(chat.id, user.id if user else 0):
        await query.answer("Espera un instante antes de tocar de nuevo.", show_alert=False)
        return False
    return True
