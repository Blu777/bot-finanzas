"""Centralized logging configuration with secret redaction."""
from __future__ import annotations

import logging
import re
from collections.abc import Iterable

_TG_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")
_BEARER_RE = re.compile(r"(Bearer\s+)\S+", re.IGNORECASE)
_QUERY_KEY_RE = re.compile(r"([?&](?:key|api_key|token)=)[^&\s'\"]+", re.IGNORECASE)


class SecretRedactingFilter(logging.Filter):
    """Redacts configured secrets and common credential patterns from log records."""

    def __init__(self, secrets: Iterable[str] = ()):
        super().__init__()
        self._secrets: set[str] = set()
        self.add_secrets(secrets)

    def add_secrets(self, secrets: Iterable[str]) -> None:
        for s in secrets:
            val = (s or "").strip()
            if len(val) >= 6:
                self._secrets.add(val)

    def _redact(self, text: str) -> str:
        out = text
        for secret in self._secrets:
            if secret in out:
                out = out.replace(secret, "[REDACTED]")
        out = _TG_BOT_TOKEN_RE.sub("bot[REDACTED]", out)
        out = _BEARER_RE.sub(r"\1[REDACTED]", out)
        out = _QUERY_KEY_RE.sub(r"\1[REDACTED]", out)
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = self._redact(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if record.exc_text:
                record.exc_text = self._redact(record.exc_text)
        except Exception:  # noqa: S110 - never crash logging inside a log filter
            pass
        return True


_REDACTING_FILTER = SecretRedactingFilter()


def register_log_secrets(secrets: Iterable[str]) -> None:
    """Register secret values to be redacted from all root log handlers."""
    _REDACTING_FILTER.add_secrets(secrets)
    root = logging.getLogger()
    for handler in root.handlers:
        if _REDACTING_FILTER not in handler.filters:
            handler.addFilter(_REDACTING_FILTER)


def configure_logging(level: int = logging.INFO, *, secrets: Iterable[str] = ()) -> None:
    logging.basicConfig(
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        level=level,
    )
    register_log_secrets(secrets)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("google_genai").setLevel(logging.WARNING)
