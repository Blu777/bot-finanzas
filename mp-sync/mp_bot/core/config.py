"""Centralized configuration loaded from environment variables (zero import-time I/O)."""
from __future__ import annotations

import os
import re
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

DEFAULT_GEMINI_MODEL = "gemini-3.1-flash-lite"


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn"
    )


def _normalize_account_key(value: str) -> str:
    return re.sub(r"\s+", " ", _strip_accents(value).lower()).strip()


def parse_asset_account_map(raw: str, *, default_asset_id: int) -> dict[str, int]:
    """Parse 'Efectivo:1,Banco:2,MP:3' into an alias -> Firefly account_id map."""
    accounts: dict[str, int] = {"default": int(default_asset_id)}
    for item in (raw or "").split(","):
        if ":" not in item:
            continue
        name, value = item.split(":", 1)
        name = name.strip()
        try:
            account_id = int(value.strip())
        except ValueError:
            continue
        if name and account_id > 0:
            accounts[name] = account_id
    return accounts


def resolve_asset_account_id(
    account_name: str,
    account_map: dict[str, int] | None,
    *,
    default_asset_id: int,
) -> int:
    """Resolve an account alias to a Firefly III asset account_id with safe fallback."""
    if not account_map:
        return int(default_asset_id)
    default_id = int(account_map.get("default", default_asset_id))
    needle = _normalize_account_key(account_name)
    if not needle:
        return default_id

    normalized = {
        _normalize_account_key(alias): int(account_id)
        for alias, account_id in account_map.items()
        if alias != "default"
    }
    if needle in normalized:
        return normalized[needle]
    for alias, account_id in normalized.items():
        if alias and (alias in needle or needle in alias):
            return account_id
    if "mercado pago" in needle and "mp" in normalized:
        return normalized["mp"]
    return default_id


@dataclass(frozen=True)
class Settings:
    bot_token: str
    allowed_chats: frozenset[int]
    firefly_url: str
    firefly_token: str
    asset_id: int
    asset_accounts: dict[str, int]
    currency: str = "ARS"
    rule_group_title: str = "mp-bot"
    gemini_api_key: str = ""
    gemini_model: str = DEFAULT_GEMINI_MODEL
    gemini_use_search: bool = True
    local_ledger_csv: str = "/data/ledger.sqlite"
    mp_rules_file: str = ""
    sync_interval_seconds: int = 300
    weekly_summary_enabled: bool = True
    weekly_summary_hour: int = 20
    max_upload_bytes: int = 10 * 1024 * 1024
    max_import_rows: int = 5000
    heartbeat_file: str = str(Path(tempfile.gettempdir()) / "mp_bot_heartbeat")

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Settings:
        source = env if env is not None else os.environ
        errors: list[str] = []

        def require(name: str) -> str:
            val = source.get(name, "").strip()
            if not val:
                errors.append(f"Requerida: {name}")
            return val

        def optional(name: str, default: str = "") -> str:
            val = source.get(name)
            if val is None:
                return default
            stripped = val.strip()
            return stripped if stripped else default

        bot_token = require("TELEGRAM_BOT_TOKEN")
        firefly_url = require("FIREFLY_URL")
        firefly_token = require("FIREFLY_PERSONAL_TOKEN")

        raw_allowed = source.get("TELEGRAM_ALLOWED_CHATS", "").strip()
        allowed_chats: frozenset[int] = frozenset()
        if raw_allowed:
            try:
                allowed_chats = frozenset(
                    int(x.strip()) for x in raw_allowed.split(",") if x.strip()
                )
            except ValueError as exc:
                errors.append(f"TELEGRAM_ALLOWED_CHATS contiene valores no numericos: {exc}")

        raw_asset_id = optional("FIREFLY_ASSET_ACCOUNT_ID", "0")
        asset_id = 0
        try:
            asset_id = int(raw_asset_id)
            if asset_id <= 0:
                errors.append("FIREFLY_ASSET_ACCOUNT_ID debe ser un entero positivo")
        except ValueError:
            errors.append(
                f"FIREFLY_ASSET_ACCOUNT_ID no es un entero valido: {raw_asset_id!r}"
            )

        def positive_int(name: str, default: int) -> int:
            raw = optional(name, str(default))
            try:
                parsed = int(raw)
                if parsed <= 0:
                    errors.append(f"{name} debe ser un entero positivo")
                    return default
                return parsed
            except ValueError:
                errors.append(f"{name} no es un entero valido: {raw!r}")
                return default

        sync_interval = positive_int("SYNC_INTERVAL_SECONDS", 300)
        raw_weekly_hour = optional("WEEKLY_SUMMARY_HOUR", "20")
        weekly_hour = 20
        try:
            weekly_hour = int(raw_weekly_hour)
            if not (0 <= weekly_hour <= 23):
                errors.append("WEEKLY_SUMMARY_HOUR debe estar entre 0 y 23")
                weekly_hour = 20
        except ValueError:
            errors.append(f"WEEKLY_SUMMARY_HOUR no es un entero valido: {raw_weekly_hour!r}")
        max_upload = positive_int("MAX_UPLOAD_BYTES", 10 * 1024 * 1024)
        max_rows = positive_int("MAX_IMPORT_ROWS", 5000)

        if errors:
            raise OSError(
                "Configuracion del bot invalida:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

        return cls(
            bot_token=bot_token,
            allowed_chats=allowed_chats,
            firefly_url=firefly_url.rstrip("/"),
            firefly_token=firefly_token,
            asset_id=asset_id,
            asset_accounts=parse_asset_account_map(
                source.get("FIREFLY_ASSET_ACCOUNTS", ""),
                default_asset_id=asset_id,
            ),
            currency=optional("CURRENCY", "ARS").upper(),
            rule_group_title=optional("RULE_GROUP_TITLE", "mp-bot"),
            gemini_api_key=source.get("GEMINI_API_KEY", "").strip(),
            gemini_model=optional("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
            gemini_use_search=optional("GEMINI_USE_SEARCH", "true").lower()
            not in {"0", "false", "no", "off"},
            local_ledger_csv=optional("LOCAL_LEDGER_CSV", "/data/ledger.sqlite"),
            mp_rules_file=source.get("MP_RULES_FILE", "").strip(),
            sync_interval_seconds=sync_interval,
            weekly_summary_enabled=optional("WEEKLY_SUMMARY_ENABLED", "true").lower()
            not in {"0", "false", "no", "off"},
            weekly_summary_hour=weekly_hour,
            max_upload_bytes=max_upload,
            max_import_rows=max_rows,
            heartbeat_file=optional(
                "HEARTBEAT_FILE",
                str(Path(tempfile.gettempdir()) / "mp_bot_heartbeat"),
            ),
        )
