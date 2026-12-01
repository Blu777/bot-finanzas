"""End-to-end tests covering all Telegram bot commands, inline editing, undo, rules, and multimodal flows."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from mp_bot.bot.context import RUNTIME_KEY, BotRuntime
from mp_bot.bot.handlers.commands import (
    cmd_buscar,
    cmd_estado,
    cmd_id,
    cmd_resumen,
    cmd_retry,
    cmd_saldo,
    cmd_start,
    cmd_ultimos,
    cmd_version,
)
from mp_bot.bot.handlers.documents import handle_document
from mp_bot.bot.handlers.expenses import handle_other, on_cat_confirm, on_nl_confirm
from mp_bot.bot.handlers.multimodal import handle_photo, handle_voice_or_audio
from mp_bot.bot.handlers.rules import (
    cmd_aplicar_reglas,
    cmd_aprender,
    cmd_borrar_regla,
    cmd_categorias,
    cmd_categorizar,
    cmd_reglas,
)
from mp_bot.bot.handlers.undo import cmd_deshacer, on_undo_callback
from mp_bot.bot.security import PendingStore, RateLimiter
from mp_bot.clients.firefly import FireflyError
from mp_bot.core.config import Settings
from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.services.sync import SyncService
from mp_bot.storage.ledger import Ledger


class _FullMockFirefly:
    def __init__(self) -> None:
        self.categories = ["Supermercado", "Transporte", "Salidas"]
        self.rules: list[dict[str, Any]] = []
        self.created_txs: list[dict[str, Any]] = []
        self.deleted_txs: list[int] = []
        self.triggered_groups: list[str] = []
        self.fail_categories = False

    async def list_categories(self) -> list[dict[str, Any]]:
        if self.fail_categories:
            raise FireflyError("down", status_code=503)
        return [{"id": str(i), "attributes": {"name": c}} for i, c in enumerate(self.categories, 1)]

    async def get_or_create_category(self, name: str) -> dict[str, Any]:
        if name not in self.categories:
            self.categories.append(name)
        return {"id": "99", "attributes": {"name": name}}

    async def get_or_create_rule_group(self, title: str = "mp-bot") -> dict[str, Any]:
        return {"id": "7", "attributes": {"title": title}}

    async def list_rules(self, rule_group_id: str | int | None = None) -> list[dict[str, Any]]:
        return self.rules

    async def find_rule_by_title(self, rule_group_id: str | int, title: str) -> dict[str, Any] | None:
        for r in self.rules:
            if r["attributes"]["title"].lower() == title.lower():
                return r
        return None

    async def create_keyword_to_category_rule(
        self, rule_group_id: str | int, keyword: str, category_name: str
    ) -> dict[str, Any]:
        rule = {"id": str(len(self.rules) + 1), "attributes": {"title": f"{keyword} -> {category_name}"}}
        self.rules.append(rule)
        return rule

    async def delete_rule(self, rule_id: str | int) -> None:
        self.rules = [r for r in self.rules if str(r["id"]) != str(rule_id)]

    async def trigger_rule_group(self, rule_group_id: str | int) -> None:
        self.triggered_groups.append(str(rule_group_id))

    async def list_asset_accounts(self) -> list[dict[str, Any]]:
        return [
            {"id": "1", "attributes": {"name": "Mercado Pago ARS", "active": True, "current_balance": "50000.00", "currency_code": "ARS"}},
            {"id": "2", "attributes": {"name": "Banco Galicia", "active": True, "current_balance": "120000.00", "currency_code": "ARS"}},
        ]

    async def get_account(self, account_id: str | int) -> dict[str, Any] | None:
        for a in await self.list_asset_accounts():
            if str(a["id"]) == str(account_id):
                return a
        return None

    async def find_transaction_id_by_external_id(self, external_id: str) -> str | None:
        return None

    async def create_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        self.created_txs.append(payload)
        return {"data": {"id": str(len(self.created_txs))}}

    async def delete_transaction(self, group_id: str | int) -> None:
        self.deleted_txs.append(int(group_id))

    async def search_transactions(self, query: str, limit: int = 200) -> list[dict[str, Any]]:
        return []


class _FullMockGemini:
    async def parse_text_expense(
        self, text: str, *, categories: list[str], account_aliases: list[str], today: date, default_currency: str
    ) -> ParsedExpense:
        return ParsedExpense(
            amount_cents=-9900,
            description="Veterinaria",
            category="Mascotas",  # non-existent category -> triggers nlcat flow
            date=today.isoformat(),
            account="MP",
            currency=default_currency,
        )

    async def parse_media_expense(
        self, data: bytes, mime_type: str, *, categories: list[str], account_aliases: list[str], today: date, default_currency: str, caption: str = ""
    ) -> ParsedExpense:
        return ParsedExpense(
            amount_cents=-24500,
            description="Ticket Farmacity",
            category="Salidas",
            date=today.isoformat(),
            account="MP",
            currency=default_currency,
            needs_confirmation=True,
            warnings=[f"Extraido de {mime_type}"],
        )

    async def categorize_batch(self, txs: list[dict[str, Any]], categories: list[str]) -> list[str]:
        return ["Salidas"] * len(txs)


def _setup_env(tmp_path: Path, *, allowed: frozenset[int] = frozenset({100}), with_gemini: bool = True) -> tuple[BotRuntime, Any, _FullMockFirefly]:
    ff = _FullMockFirefly()
    ledger = Ledger(tmp_path / "e2e.sqlite")
    settings = Settings(
        bot_token="123:test",
        allowed_chats=allowed,
        firefly_url="http://ff.local",
        firefly_token="pat",
        asset_id=1,
        asset_accounts={"default": 1, "MP": 1, "Banco": 2},
    )
    rt = BotRuntime(
        settings=settings,
        firefly=ff,  # type: ignore[arg-type]
        ledger=ledger,
        sync=SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts=settings.asset_accounts),  # type: ignore[arg-type]
        gemini=_FullMockGemini() if with_gemini else None,  # type: ignore[arg-type]
        rate_limiter=RateLimiter(min_interval_s=0.0),
        pending_store=PendingStore(ttl_seconds=60.0),
    )
    ctx = SimpleNamespace(
        application=SimpleNamespace(bot_data={RUNTIME_KEY: rt}),
        bot=SimpleNamespace(send_chat_action=AsyncMock()),
        args=[],
    )
    return rt, ctx, ff


def _msg_update(chat_id: int = 100, user_id: int = 1, text: str = "", **msg_kwargs: Any) -> Any:
    msg = SimpleNamespace(
        chat_id=chat_id,
        text=text,
        caption="",
        reply_text=AsyncMock(return_value=SimpleNamespace(message_id=501)),
        **msg_kwargs,
    )
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=user_id, username="tiago"),
        message=msg,
    )


@pytest.mark.asyncio
async def test_basic_commands_and_authorization(tmp_path: Path) -> None:
    rt, ctx, ff = _setup_env(tmp_path)

    # Unauthorized chat blocked everywhere
    unauth = _msg_update(chat_id=999)
    await cmd_start(unauth, ctx)
    assert "no autorizado" in unauth.message.reply_text.call_args.args[0].lower()
    await cmd_id(unauth, ctx)
    assert "no autorizado" in unauth.message.reply_text.call_args.args[0].lower()

    # /id allowed when allowed_chats is empty
    rt_open, ctx_open, _ = _setup_env(tmp_path / "open", allowed=frozenset())
    u_open = _msg_update(chat_id=777, user_id=42)
    await cmd_id(u_open, ctx_open)
    assert "chat_id: 777" in u_open.message.reply_text.call_args.args[0]

    # Authorized commands
    u = _msg_update()
    await cmd_start(u, ctx)
    assert "/resumen" in u.message.reply_text.call_args.args[0]

    await cmd_version(u, ctx)
    assert "v2.0.0" in u.message.reply_text.call_args.args[0]

    await cmd_estado(u, ctx)
    assert "Firefly: OK" in u.message.reply_text.call_args.args[0]

    ff.fail_categories = True
    await cmd_estado(u, ctx)
    assert "Firefly: ERROR" in u.message.reply_text.call_args.args[0]
    ff.fail_categories = False

    # /saldo all, alias, substring, not found
    await cmd_saldo(u, ctx)
    assert "Banco Galicia" in u.message.reply_text.call_args.args[0]
    ctx.args = ["Banco"]
    await cmd_saldo(u, ctx)
    assert "Banco Galicia" in u.message.reply_text.call_args.args[0]
    ctx.args = ["Inexistente"]
    await cmd_saldo(u, ctx)
    assert "No encontre" in u.message.reply_text.call_args.args[0]

    # /resumen invalid arg
    ctx.args = ["invalid"]
    await cmd_resumen(u, ctx)
    assert "Uso: /resumen" in u.message.reply_text.call_args.args[0]

    # /ultimos & /buscar & /retry
    rt.ledger.append(LedgerRow(date="2026-11-15", description="Nafta YPF", amount_cents=-1500000, category="Transporte"))
    ctx.args = ["bad"]
    await cmd_ultimos(u, ctx)
    assert "Uso: /ultimos" in u.message.reply_text.call_args.args[0]
    ctx.args = ["5"]
    await cmd_ultimos(u, ctx)
    assert "Nafta YPF" in u.message.reply_text.call_args.args[0]

    ctx.args = ["YPF"]
    await cmd_buscar(u, ctx)
    assert "Nafta YPF" in u.message.reply_text.call_args.args[0]

    ctx.args = []
    await cmd_retry(u, ctx)
    assert "Sincronizadas: 1" in u.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_rules_commands_e2e(tmp_path: Path) -> None:
    rt, ctx, ff = _setup_env(tmp_path)
    u = _msg_update()

    await cmd_categorias(u, ctx)
    assert "Supermercado" in u.message.reply_text.call_args.args[0]

    await cmd_reglas(u, ctx)
    assert "sin reglas" in u.message.reply_text.call_args.args[0]

    u_bad = _msg_update(text="/aprender sin_flecha")
    await cmd_aprender(u_bad, ctx)
    assert "Uso:" in u_bad.message.reply_text.call_args.args[0]

    u_ok = _msg_update(text="/aprender coto => Supermercado")
    await cmd_aprender(u_ok, ctx)
    assert "Regla #1 creada" in u_ok.message.reply_text.call_args.args[0]

    # Duplicate rule detected
    await cmd_aprender(u_ok, ctx)
    assert "Ya existe la regla #1" in u_ok.message.reply_text.call_args.args[0]

    await cmd_reglas(u, ctx)
    assert "coto -> Supermercado" in u.message.reply_text.call_args.args[0]

    ctx.args = ["1"]
    await cmd_borrar_regla(u, ctx)
    assert "Regla #1 borrada" in u.message.reply_text.call_args.args[0]

    await cmd_aplicar_reglas(u, ctx)
    assert ff.triggered_groups == ["7"]

    await cmd_categorizar(u, ctx)
    assert "Categorizadas por reglas: 0" in u.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_inline_edit_category_account_amount_and_save(tmp_path: Path) -> None:
    rt, ctx, ff = _setup_env(tmp_path)
    # 'mañana' forces needs_confirmation=True so inline edit keyboard is shown
    u = _msg_update(text="mañana 10k nafta")
    await handle_other(u, ctx)
    token = next(iter(rt.pending_store._items))

    def cb_update(data: str) -> Any:
        q = SimpleNamespace(
            data=data,
            message=SimpleNamespace(message_id=501),
            from_user=SimpleNamespace(id=1, username="tiago"),
            answer=AsyncMock(),
            edit_message_text=AsyncMock(),
        )
        return SimpleNamespace(
            effective_chat=SimpleNamespace(id=100),
            effective_user=SimpleNamespace(id=1, username="tiago"),
            callback_query=q,
        )

    # 1. Change category to index 2 ("Salidas")
    await on_nl_confirm(cb_update(f"nlc:ecat:{token}"), ctx)
    await on_nl_confirm(cb_update(f"nlc:scat:{token}:2"), ctx)

    # 2. Change account to index 1 ("Banco")
    await on_nl_confirm(cb_update(f"nlc:eacc:{token}"), ctx)
    await on_nl_confirm(cb_update(f"nlc:sacc:{token}:1"), ctx)

    # 3. Edit amount via reply text ("22.5k")
    await on_nl_confirm(cb_update(f"nlc:eamt:{token}"), ctx)
    u_amt = _msg_update(text="22.5k")
    await handle_other(u_amt, ctx)

    # 4. Confirm and verify persisted values
    await on_nl_confirm(cb_update(f"nlc:ok:{token}"), ctx)
    rows = rt.ledger.read_all()
    assert len(rows) == 1
    assert rows[0].amount_cents == -2250000
    assert rows[0].category == "Salidas"
    assert rows[0].account == "Banco"
    assert len(ff.created_txs) == 1


@pytest.mark.asyncio
async def test_new_category_prompt_and_interactive_undo(tmp_path: Path) -> None:
    rt, ctx, ff = _setup_env(tmp_path)

    # Phrase without rule-based category -> LLM returns new category 'Mascotas' -> triggers nlcat
    u = _msg_update(text="compre alimento perro 99")
    await handle_other(u, ctx)
    token = next(iter(rt.pending_store._items))

    q = SimpleNamespace(
        data=f"nlcat:create:{token}",
        message=SimpleNamespace(message_id=501),
        from_user=SimpleNamespace(id=1, username="tiago"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await on_cat_confirm(
        SimpleNamespace(effective_chat=SimpleNamespace(id=100), effective_user=SimpleNamespace(id=1, username="tiago"), callback_query=q),
        ctx,
    )
    assert "Mascotas" in ff.categories
    rows = rt.ledger.read_all()
    assert len(rows) == 1 and rows[0].firefly_id == "1"

    # Interactive /deshacer -> pick -> confirm
    u_undo = _msg_update()
    await cmd_deshacer(u_undo, ctx)
    undo_token = next(iter(rt.pending_store._items))
    row_id = rows[0]._row_index

    q_pick = SimpleNamespace(
        data=f"undo:pick:{undo_token}:{row_id}",
        message=SimpleNamespace(message_id=501),
        from_user=SimpleNamespace(id=1, username="tiago"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await on_undo_callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=100), effective_user=SimpleNamespace(id=1, username="tiago"), callback_query=q_pick),
        ctx,
    )
    assert "Confirmar borrado" in q_pick.edit_message_text.call_args.args[0]

    q_ok = SimpleNamespace(
        data=f"undo:ok:{undo_token}:{row_id}",
        message=SimpleNamespace(message_id=501),
        from_user=SimpleNamespace(id=1, username="tiago"),
        answer=AsyncMock(),
        edit_message_text=AsyncMock(),
    )
    await on_undo_callback(
        SimpleNamespace(effective_chat=SimpleNamespace(id=100), effective_user=SimpleNamespace(id=1, username="tiago"), callback_query=q_ok),
        ctx,
    )
    assert ff.deleted_txs == [1]
    assert rt.ledger.read_all() == []


@pytest.mark.asyncio
async def test_documents_json_pdf_and_photo_multimodal(tmp_path: Path) -> None:
    rt, ctx, _ = _setup_env(tmp_path)

    # 1. Unsupported extension rejected with HTML escape & path traversal stripping
    bad_doc = SimpleNamespace(file_size=100, file_name="../../<b>virus.exe", get_file=AsyncMock())
    u_bad = _msg_update(document=bad_doc)
    await handle_document(u_bad, ctx)
    reply_bad = u_bad.message.reply_text.call_args.args[0]
    assert "&lt;b&gt;virus.exe" in reply_bad
    assert ".." not in reply_bad

    # 2. JSON upload imported cleanly
    payload_bytes = json.dumps(
        {
            "meta": {"moneda": "ARS"},
            "movimientos": [
                {"fecha": "2026-11-20", "operation_id": "op-555", "descripcion_original": "Pago Tuenti", "monto": -8000.0}
            ],
        }
    ).encode("utf-8")

    async def _download_json(*, custom_path: str) -> None:
        Path(custom_path).write_bytes(payload_bytes)

    json_doc = SimpleNamespace(
        file_size=len(payload_bytes),
        file_name="resumen.json",
        get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=_download_json)),
    )
    u_json = _msg_update(document=json_doc)
    await handle_document(u_json, ctx)
    assert rt.ledger.find_by_operation_id("op-555") is not None

    # 3. PDF receipt -> multimodal Gemini confirmation
    pdf_doc = SimpleNamespace(
        file_size=500,
        file_name="comprobante.pdf",
        get_file=AsyncMock(return_value=SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"%PDF-1.4")))),
    )
    u_pdf = _msg_update(document=pdf_doc)
    await handle_document(u_pdf, ctx)
    assert len(rt.pending_store._items) == 1

    # 4. Photo receipt -> multimodal Gemini confirmation
    photo = SimpleNamespace(
        file_size=500,
        get_file=AsyncMock(return_value=SimpleNamespace(download_as_bytearray=AsyncMock(return_value=bytearray(b"\xff\xd8\xff")))),
    )
    u_photo = _msg_update(photo=[photo])
    await handle_photo(u_photo, ctx)
    assert len(rt.pending_store._items) == 2

    # 5. Oversized voice rejected before download
    big_voice = SimpleNamespace(file_size=6 * 1024 * 1024, mime_type="audio/ogg", get_file=AsyncMock())
    u_voice = _msg_update(voice=big_voice, audio=None)
    await handle_voice_or_audio(u_voice, ctx)
    big_voice.get_file.assert_not_called()
    assert "5 mb" in u_voice.message.reply_text.call_args.args[0].lower()
