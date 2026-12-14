"""Integration tests for Telegram bot security, PendingStore, /resumen, /cuentas, inline edit, and multimodal."""
from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mp_bot.bot.context import RUNTIME_KEY, BotRuntime
from mp_bot.bot.formatting import sanitize_error
from mp_bot.bot.handlers.commands import cmd_cuentas, cmd_resumen
from mp_bot.bot.handlers.documents import handle_document
from mp_bot.bot.handlers.expenses import handle_other, on_nl_confirm
from mp_bot.bot.handlers.multimodal import handle_voice_or_audio
from mp_bot.bot.security import PendingStore, RateLimiter
from mp_bot.clients.firefly import FireflyError
from mp_bot.core.config import Settings
from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.services.sync import SyncService
from mp_bot.storage.ledger import Ledger


class _MockFirefly:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def list_categories(self) -> list[dict[str, Any]]:
        return [
            {"id": "1", "attributes": {"name": "Compras online"}},
            {"id": "2", "attributes": {"name": "Salidas"}},
        ]

    async def list_asset_accounts(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "1",
                "attributes": {
                    "name": "Mercado Pago ARS",
                    "active": True,
                    "current_balance": "150000.00",
                    "currency_code": "ARS",
                },
            }
        ]

    async def find_transaction_id_by_external_id(self, external_id: str) -> str | None:
        return None

    async def create_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created.append(payload)
        return {"data": {"id": str(len(self.created))}}


class _MockGemini:
    async def parse_media_expense(
        self,
        data: bytes,
        mime_type: str,
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
        caption: str = "",
    ) -> ParsedExpense:
        return ParsedExpense(
            amount_cents=-1500000,
            description="Sushi",
            category="Salidas",
            date=today.isoformat(),
            account="MP",
            currency="ARS",
            needs_confirmation=True,
            warnings=["Extraido de nota de voz; revisar antes de guardar."],
        )


def _make_runtime(tmp_path: Path) -> BotRuntime:
    settings = Settings(
        bot_token="123:test",
        allowed_chats=frozenset({100}),
        firefly_url="http://firefly.internal:8080",
        firefly_token="super-secret",
        asset_id=1,
        asset_accounts={"default": 1, "MP": 1, "Banco": 2},
        max_upload_bytes=1024,
    )
    ff = _MockFirefly()
    ledger = Ledger(tmp_path / "bot.sqlite")
    sync = SyncService(
        ledger=ledger,
        firefly=ff,  # type: ignore[arg-type]
        asset_id=1,
        asset_accounts=settings.asset_accounts,
    )
    return BotRuntime(
        settings=settings,
        firefly=ff,  # type: ignore[arg-type]
        ledger=ledger,
        sync=sync,
        gemini=_MockGemini(),  # type: ignore[arg-type]
        rate_limiter=RateLimiter(min_interval_s=0.0),
        pending_store=PendingStore(ttl_seconds=60.0),
    )


def _make_context(rt: BotRuntime, args: list[str] | None = None) -> Any:
    return SimpleNamespace(
        application=SimpleNamespace(bot_data={RUNTIME_KEY: rt}),
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        args=args or [],
    )


def test_pending_store_ownership_and_ttl() -> None:
    store = PendingStore(ttl_seconds=0.05)
    act = store.create(kind="nl_confirm", chat_id=100, user_id=1, message_id=50, payload={})

    # Wrong user rejected
    found, err = store.get(act.token, chat_id=100, user_id=2, message_id=50)
    assert found is None and "Solo quien creo" in err

    # Wrong message rejected
    found, err = store.get(act.token, chat_id=100, user_id=1, message_id=99)
    assert found is None and "botonera" in err

    # TTL expiration
    time.sleep(0.08)
    found, err = store.get(act.token, chat_id=100, user_id=1, message_id=50)
    assert found is None and "expirada" in err


def test_sanitize_error_hides_internal_details() -> None:
    err = FireflyError("GET http://10.0.0.5:8080/api -> 500: SQLSTATE secret", status_code=500)
    safe = sanitize_error(err)
    assert "10.0.0.5" not in safe
    assert "SQLSTATE" not in safe
    assert "500" in safe


@pytest.mark.asyncio
async def test_commands_resumen_and_cuentas(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    rt.ledger.append(
        LedgerRow(date="2026-11-15", description="Sushi", amount_cents=-1500000, category="Salidas")
    )
    msg = SimpleNamespace(chat_id=100, reply_text=AsyncMock())
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg,
    )
    await cmd_resumen(update, _make_context(rt, args=["2026-11"]))  # type: ignore[arg-type]
    sent_resumen = msg.reply_text.call_args.args[0]
    assert "Salidas" in sent_resumen and "$15,000.00" in sent_resumen

    msg.reply_text.reset_mock()
    await cmd_cuentas(update, _make_context(rt))  # type: ignore[arg-type]
    sent_cuentas = msg.reply_text.call_args.args[0]
    assert "Mercado Pago ARS" in sent_cuentas and "Banco" in sent_cuentas


@pytest.mark.asyncio
async def test_installments_inline_edit_and_split_flow(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    sent_msg = SimpleNamespace(message_id=77)
    msg = SimpleNamespace(chat_id=100, text="heladera 300k en 3 cuotas", reply_text=AsyncMock(return_value=sent_msg))
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg,
    )
    ctx = _make_context(rt)
    await handle_other(update, ctx)  # type: ignore[arg-type]
    assert len(rt.pending_store._items) == 1
    token = next(iter(rt.pending_store._items))

    # Another user in the same chat cannot confirm
    bad_query = SimpleNamespace(
        data=f"nlc:split:{token}",
        message=SimpleNamespace(message_id=77),
        from_user=SimpleNamespace(id=2, username="intruso"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    bad_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=2, username="intruso"),
        callback_query=bad_query,
    )
    await on_nl_confirm(bad_update, ctx)  # type: ignore[arg-type]
    assert "Solo quien creo" in bad_query.edit_message_text.call_args.args[0]

    # Owner clicks split -> creates 3 monthly installments in SQLite and Firefly
    ok_query = SimpleNamespace(
        data=f"nlc:split:{token}",
        message=SimpleNamespace(message_id=77),
        from_user=SimpleNamespace(id=1, username="tiago"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    ok_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        callback_query=ok_query,
    )
    await on_nl_confirm(ok_update, ctx)  # type: ignore[arg-type]
    rows = rt.ledger.read_all()
    assert len(rows) == 3
    assert sum(r.amount_cents for r in rows) == -30000000
    assert "Cuota 1/3" in rows[0].description


@pytest.mark.asyncio
async def test_voice_multimodal_and_document_size_limit(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    ctx = _make_context(rt)

    # Voice note -> parsed by Gemini -> opens confirmation
    tg_file = SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"ogg-bytes")))
    voice = SimpleNamespace(file_size=500, mime_type="audio/ogg", get_file=AsyncMock(return_value=tg_file))
    msg = SimpleNamespace(
        chat_id=100,
        voice=voice,
        audio=None,
        caption="",
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=88)),
    )
    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg,
    )
    await handle_voice_or_audio(update, ctx)  # type: ignore[arg-type]
    assert len(rt.pending_store._items) == 1

    # Oversized document -> rejected before download
    doc = SimpleNamespace(file_size=999_999, file_name="huge.csv", get_file=AsyncMock())
    doc_msg = SimpleNamespace(chat_id=100, document=doc, reply_text=AsyncMock())
    doc_update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=doc_msg,
    )
    await handle_document(doc_update, ctx)  # type: ignore[arg-type]
    doc.get_file.assert_not_called()
    assert "limite maximo" in doc_msg.reply_text.call_args.args[0].lower()


@pytest.mark.asyncio
async def test_inline_json_text_import_raw_fenced_and_invalid(tmp_path: Path) -> None:
    rt = _make_runtime(tmp_path)
    rt.gemini = None
    ctx = _make_context(rt)

    # 1. Raw JSON array pasted directly in chat
    raw_json = (
        '[{"operation_id": "inline-01", "fecha": "2026-12-11T15:53:00-03:00", '
        '"descripcion_original": "Sube", "monto": -5000}]'
    )
    msg1 = SimpleNamespace(chat_id=100, text=raw_json, reply_text=AsyncMock())
    u1 = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg1,
    )
    await handle_other(u1, ctx)  # type: ignore[arg-type]
    row1 = rt.ledger.find_by_operation_id("inline-01")
    assert row1 is not None
    assert row1.date == "2026-12-11T15:53:00-03:00"
    assert row1.amount_cents == -500000

    # 2. Markdown-fenced ```json block
    fenced_json = (
        "```json\n"
        '[{"operation_id": "inline-02", "fecha": "2026-12-12T20:15:00-03:00", '
        '"descripcion_original": "Sala de ensayo", "monto": -10000}]\n'
        "```"
    )
    msg2 = SimpleNamespace(chat_id=100, text=fenced_json, reply_text=AsyncMock())
    u2 = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg2,
    )
    await handle_other(u2, ctx)  # type: ignore[arg-type]
    row2 = rt.ledger.find_by_operation_id("inline-02")
    assert row2 is not None
    assert row2.category == "Bajo"

    # 3. Broken JSON containing operation_id -> clear JSON error instead of NL parser
    bad_json = '[{"operation_id": "inline-03", "monto": -5000,}]'
    msg3 = SimpleNamespace(chat_id=100, text=bad_json, reply_text=AsyncMock())
    u3 = SimpleNamespace(
        effective_chat=SimpleNamespace(id=100),
        effective_user=SimpleNamespace(id=1, username="tiago"),
        message=msg3,
    )
    await handle_other(u3, ctx)  # type: ignore[arg-type]
    assert "json invalido" in msg3.reply_text.call_args.args[0].lower()
