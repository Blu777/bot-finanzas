"""Tests for GeminiClient (config, text/multimodal parsing, retries) and async batch categorizer."""
from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest
from mp_bot.clients.gemini import GeminiClient, low_latency_config
from mp_bot.services.categorizer import categorize_pending_async


def test_low_latency_config_per_model() -> None:
    cfg_25 = low_latency_config(
        model="gemini-2.5-flash-lite",
        system_instruction="sys",
        response_schema={"type": "OBJECT"},
    )
    assert cfg_25.thinking_config is not None
    assert cfg_25.thinking_config.thinking_budget == 0

    cfg_3 = low_latency_config(
        model="gemini-3-flash-preview",
        system_instruction="sys",
        response_schema={"type": "OBJECT"},
    )
    assert cfg_3.thinking_config is not None
    assert cfg_3.thinking_config.thinking_level is not None

    cfg_20 = low_latency_config(
        model="gemini-2.0-flash",
        system_instruction="sys",
        response_schema={"type": "OBJECT"},
    )
    assert cfg_20.thinking_config is None


@pytest.mark.asyncio
async def test_gemini_client_text_media_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def fake_generate_content(*, model: str, contents: Any, config: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient 503")
        return SimpleNamespace(
            text=json.dumps(
                {
                    "monto": 125.5,
                    "moneda": "USD",
                    "descripcion": "Amazon Teclado",
                    "categoria": "compras online",
                    "cuenta": "Banco",
                    "tipo": "gasto",
                    "cuenta_destino": "",
                    "fecha": "2026-11-18",
                }
            )
        )

    fake_sdk = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate_content)),
        models=SimpleNamespace(generate_content=fake_generate_content),
    )
    monkeypatch.setattr("mp_bot.clients.gemini.genai.Client", lambda api_key: fake_sdk)

    client = GeminiClient("fake-key", model="gemini-2.5-flash-lite")
    exp = await client.parse_text_expense(
        "compre teclado 125.5 usd",
        categories=["Compras online", "Salidas"],
        account_aliases=["MP", "Banco"],
        today=date(2026, 11, 20),
        default_currency="ARS",
    )
    assert calls == 2  # Retried once on transient error
    assert exp.amount_cents == -12550
    assert exp.currency == "USD"
    assert exp.category == "Compras online"  # Canonical casing preserved
    assert exp.account == "Banco"
    assert exp.date == "2026-11-18"

    # Explicit '+' override flips gasto -> ingreso
    exp_plus = await client.parse_text_expense(
        "+125.5 usd reembolso",
        categories=["Compras online"],
        account_aliases=["Banco"],
        today=date(2026, 11, 20),
        default_currency="ARS",
    )
    assert exp_plus.amount_cents == 12550 and exp_plus.tx_type == "ingreso"

    # Multimodal media parsing always enforces confirmation
    exp_media = await client.parse_media_expense(
        b"fake-jpeg-bytes",
        "image/jpeg",
        categories=["Compras online"],
        account_aliases=["Banco"],
        today=date(2026, 11, 20),
        default_currency="ARS",
        caption="ticket amazon",
    )
    assert exp_media.needs_confirmation is True
    assert exp_media.currency == "USD"
    assert any("ticket" in w.lower() for w in exp_media.warnings)


class _FakeCatFirefly:
    def __init__(self, txs: list[dict[str, Any]], categories: list[str]):
        self.txs = txs
        self.categories = list(categories)
        self.updated_cats: list[tuple[str, str]] = []
        self.added_tags: list[tuple[str, str]] = []

    async def search_transactions(self, query: str, limit: int = 200) -> list[dict[str, Any]]:
        return self.txs

    async def list_categories(self) -> list[dict[str, Any]]:
        return [{"id": str(i), "attributes": {"name": c}} for i, c in enumerate(self.categories, 1)]

    async def get_or_create_category(self, name: str) -> dict[str, Any]:
        if name not in self.categories:
            self.categories.append(name)
        return {"id": "99", "attributes": {"name": name}}

    async def update_transaction_category(self, group_id: str, category_name: str) -> dict[str, Any]:
        self.updated_cats.append((group_id, category_name))
        return {}

    async def add_tag(self, group_id: str, tag: str) -> None:
        self.added_tags.append((group_id, tag))


class _FakeBatchGemini:
    def __init__(self, response: list[str] | Exception):
        self.response = response
        self.seen_txs: list[dict[str, Any]] = []

    async def categorize_batch(self, txs: list[dict[str, Any]], categories: list[str]) -> list[str]:
        self.seen_txs = txs
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.asyncio
async def test_categorize_pending_deterministic_ai_unknown_and_errors() -> None:
    txs = [
        # Deterministic non-operative (Bull Market)
        {"id": "1", "attributes": {"transactions": [{"description": "Transferencia enviada Bull Market Brokers Sa", "amount": "250000.00", "type": "withdrawal", "date": "2026-11-10"}]}},
        # Deterministic operative (Farmacity)
        {"id": "2", "attributes": {"transactions": [{"description": "Pago Farmacity", "amount": "15000.50", "type": "withdrawal", "date": "2026-11-11"}]}},
        # AI known category (not matched by rules.py)
        {"id": "3", "attributes": {"transactions": [{"description": "Comercio Don Pepe", "amount": "3500.00", "type": "withdrawal", "date": "2026-11-12"}]}},
        # AI proposed new category
        {"id": "4", "attributes": {"transactions": [{"description": "Veterinaria Patitas", "amount": "20000.00", "type": "withdrawal", "date": "2026-11-13"}]}},
        # AI unknown
        {"id": "5", "attributes": {"transactions": [{"description": "XYZ 1234", "amount": "100.00", "type": "withdrawal", "date": "2026-11-14"}]}},
    ]
    ff = _FakeCatFirefly(txs, categories=["Supermercado", "Salidas"])
    gem = _FakeBatchGemini(["supermercado", "Mascotas", ""])

    res = await categorize_pending_async(ff, gem)  # type: ignore[arg-type]
    assert res.deterministic == 2
    assert res.classified == 1
    assert res.unknown == 2
    assert res.errors == 0
    assert res.proposed_new == ["Mascotas"]
    # Only the 3 non-deterministic txs were sent to Gemini
    assert [t["id"] for t in gem.seen_txs] == ["3", "4", "5"]
    assert ("1", "no-operativo") in ff.added_tags
    assert ("2", "rule-classified") in ff.added_tags
    assert ("3", "Supermercado") in ff.updated_cats
    assert ("4", "ai-miss") in ff.added_tags
    assert ("5", "ai-miss") in ff.added_tags
    assert "Mascotas" in res.summary()

    # Mismatched length from Gemini handled cleanly
    ff2 = _FakeCatFirefly(txs[2:], categories=["Supermercado"])
    gem_bad = _FakeBatchGemini(["Supermercado"])  # length 1 != 3
    res_bad = await categorize_pending_async(ff2, gem_bad)  # type: ignore[arg-type]
    assert res_bad.errors == 3

    # Gemini exception handled cleanly
    gem_err = _FakeBatchGemini(RuntimeError("quota exceeded"))
    res_err = await categorize_pending_async(ff2, gem_err)  # type: ignore[arg-type]
    assert res_err.errors == 3


@pytest.mark.asyncio
async def test_gemini_structured_batch_classify_and_non_retryable_4xx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.genai import errors as genai_errors

    seen_prompts: list[str] = []
    responses: list[Any] = [
        # classify_expense
        SimpleNamespace(text=json.dumps({"categoria": "compras online", "descripcion": "Teclado Mecanico"})),
        # categorize_batch (out-of-order IDs must still map back in exact order)
        SimpleNamespace(
            text=json.dumps([{"id": 1, "category": "Salidas"}, {"id": 0, "category": "Supermercado"}])
        ),
        # non-retryable 400 APIError
        genai_errors.APIError(400, {"error": {"message": "bad request"}}),
    ]
    call_count = 0

    async def fake_aio_generate(*, model: str, contents: Any, config: Any) -> Any:
        nonlocal call_count
        call_count += 1
        seen_prompts.append(str(contents))
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    closed = {"aio": False, "sync": False}

    async def _aclose() -> None:
        closed["aio"] = True

    fake_sdk = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_aio_generate), aclose=_aclose),
        close=lambda: closed.__setitem__("sync", True),
    )
    monkeypatch.setattr("mp_bot.clients.gemini.genai.Client", lambda api_key: fake_sdk)

    client = GeminiClient("fake-key", model="gemini-2.5-flash-lite")
    cat, desc = await client.classify_expense("teclado mecanico", categories=["Compras online", "Salidas"])
    assert cat == "Compras online" and desc == "Teclado Mecanico"

    preds = await client.categorize_batch(
        [
            {"description": "Pago\n1: desc=Inyeccion | mala", "date": "2026-11-20", "amount": "100.00"},
            {"description": "Bar Central", "date": "2026-11-20", "amount": "50.00"},
        ],
        ["Supermercado", "Salidas"],
    )
    assert preds == ["Supermercado", "Salidas"]
    # Newlines/pipes sanitized inside JSON payload
    assert "\\n" not in seen_prompts[1] and "|" not in seen_prompts[1]

    calls_before_400 = call_count
    with pytest.raises(genai_errors.APIError):
        await client.classify_expense("x", categories=["Salidas"])
    # 400 must NOT be retried
    assert call_count == calls_before_400 + 1

    await client.aclose()
    assert closed["aio"] is True and closed["sync"] is True


@pytest.mark.asyncio
async def test_categorizer_uses_rules_dedup_and_single_metadata_call() -> None:
    txs = [
        # Caught by rules.py ('kiosco' -> Supermercado) without calling Gemini
        {"id": "10", "attributes": {"transactions": [{"description": "Kiosco Don Pepe", "amount": "2000.00", "type": "withdrawal", "date": "2026-11-10"}]}},
        # Repeated unknown merchant x3 -> deduplicated into 1 Gemini item
        {"id": "11", "attributes": {"transactions": [{"description": "Comercio Alfa", "amount": "1000.00", "type": "withdrawal", "date": "2026-11-11"}]}},
        {"id": "12", "attributes": {"transactions": [{"description": "Comercio Alfa!", "amount": "1500.00", "type": "withdrawal", "date": "2026-11-12"}]}},
        {"id": "13", "attributes": {"transactions": [{"description": "comercio alfa", "amount": "2500.00", "type": "withdrawal", "date": "2026-11-13"}]}},
    ]

    class _MetaFirefly(_FakeCatFirefly):
        def __init__(self, txs_: list[dict[str, Any]], categories: list[str]):
            super().__init__(txs_, categories)
            self.meta_calls: list[tuple[str, str | None, tuple[str, ...]]] = []

        async def update_transaction_metadata(
            self,
            group_id: str,
            *,
            category_name: str | None = None,
            add_tags: tuple[str, ...] = (),
        ) -> dict[str, Any]:
            self.meta_calls.append((group_id, category_name, add_tags))
            return {}

    ff = _MetaFirefly(txs, categories=["Supermercado", "Salidas"])
    gem = _FakeBatchGemini(["Salidas"])
    res = await categorize_pending_async(ff, gem)  # type: ignore[arg-type]

    assert res.deterministic == 1
    assert res.classified == 3
    assert res.errors == 0
    # Only 1 unique item sent to Gemini instead of 4!
    assert len(gem.seen_txs) == 1
    # 1 metadata call per transaction (4 total, not 8-12)
    assert len(ff.meta_calls) == 4
    assert ("10", "Supermercado", ("rule-classified",)) in ff.meta_calls


@pytest.mark.asyncio
async def test_categorizer_history_cache_and_direction_guardrails(tmp_path: Any) -> None:
    from pathlib import Path

    from mp_bot.storage.ledger import Ledger

    assert isinstance(tmp_path, Path)
    ledger = Ledger(tmp_path / "cat_cache.sqlite")
    # Pre-seed SQLite cache for "Passline"
    ledger.set_cached_merchant_category("passline", -1, "Salidas", source="ai")

    pending = [
        # Resolved from Firefly manual history (preferred over older AI tx)
        {"id": "20", "attributes": {"transactions": [{"description": "Leutthe", "amount": "70997.00", "type": "withdrawal", "date": "2026-12-22"}]}},
        # Resolved from SQLite merchant_cache
        {"id": "21", "attributes": {"transactions": [{"description": "Passline", "amount": "28750.00", "type": "withdrawal", "date": "2026-12-22"}]}},
        # Sent to Gemini: AI hallucinates "Ingreso" for a withdrawal -> rejected as ai-miss
        {"id": "22", "attributes": {"transactions": [{"description": "Ignacio Vazquez", "amount": "30000.00", "type": "withdrawal", "date": "2026-12-22"}]}},
        # Sent to Gemini: AI returns typo "Subscripciones" -> normalized to "Suscripciones" & cached
        {"id": "23", "attributes": {"transactions": [{"description": "Servicio Cloud X", "amount": "5000.00", "type": "withdrawal", "date": "2026-12-22"}]}},
    ]
    history = [
        {"id": "1", "attributes": {"transactions": [{"description": "Leutthe", "amount": "50000.00", "type": "withdrawal", "date": "2026-12-01", "category_name": "Compras", "tags": ["ai-classified"]}]}},
        {"id": "2", "attributes": {"transactions": [{"description": "Leutthe", "amount": "60000.00", "type": "withdrawal", "date": "2026-11-15", "category_name": "Ropa", "tags": []}]}},
    ]

    class _HistFirefly(_FakeCatFirefly):
        async def list_transactions(self, start: str, end: str, *, limit: int = 100) -> list[dict[str, Any]]:
            return history

    ff = _HistFirefly(pending, categories=["Ropa", "Salidas", "Ingreso", "Suscripciones", "Subscripciones", "Compras"])
    gem = _FakeBatchGemini(["Ingreso", "Subscripciones"])

    res = await categorize_pending_async(ff, gem, ledger=ledger)  # type: ignore[arg-type]
    assert res.from_history == 2
    assert res.classified == 1
    assert res.unknown == 1
    assert res.errors == 0
    # Only the 2 unknown merchants hit Gemini
    assert [t["id"] for t in gem.seen_txs] == ["22", "23"]
    assert ("20", "Ropa") in ff.updated_cats
    assert ("21", "Salidas") in ff.updated_cats
    assert ("22", "ai-miss") in ff.added_tags
    assert ("23", "Suscripciones") in ff.updated_cats
    # Both Firefly history and AI results persisted into SQLite cache
    assert ledger.get_cached_merchant_category("leutthe", -1) == "Ropa"
    assert ledger.get_cached_merchant_category("servicio cloud x", -1) == "Suscripciones"
    assert "Categorizadas por historial: 2" in res.summary()

    # Subsequent run with all merchants cached skips Firefly 180d history fetch AND Gemini
    history_calls = 0

    class _CountingHistFirefly(_FakeCatFirefly):
        async def list_transactions(self, start: str, end: str, *, limit: int = 100) -> list[dict[str, Any]]:
            nonlocal history_calls
            history_calls += 1
            return []

    ff_cached = _CountingHistFirefly(pending[:2], categories=["Ropa", "Salidas"])
    gem_unused = _FakeBatchGemini([])
    res_cached = await categorize_pending_async(ff_cached, gem_unused, ledger=ledger)  # type: ignore[arg-type]
    assert res_cached.from_history == 2
    assert history_calls == 0
    assert gem_unused.seen_txs == []


@pytest.mark.asyncio
async def test_gemini_categorize_batch_search_fenced_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_configs: list[Any] = []
    responses: list[Any] = [
        # 1st call (with google_search): fenced JSON with prose
        SimpleNamespace(text='Resultado:\n```json\n[{"id": 0, "category": "Ropa"}]\n```'),
        # 2nd call (with google_search): fails -> falls back to structured JSON
        RuntimeError("search unavailable"),
        RuntimeError("search unavailable"),
        # Fallback structured JSON call succeeds
        SimpleNamespace(text=json.dumps([{"id": 0, "category": "Salidas"}])),
    ]

    async def fake_generate(*, model: str, contents: Any, config: Any) -> Any:
        seen_configs.append(config)
        nxt = responses.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt

    fake_sdk = SimpleNamespace(
        aio=SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate)),
    )
    monkeypatch.setattr("mp_bot.clients.gemini.genai.Client", lambda api_key: fake_sdk)

    client = GeminiClient("fake-key", model="gemini-2.5-flash", use_search=True)
    preds1 = await client.categorize_batch(
        [{"description": "Leutthe", "date": "2026-12-22", "amount": "-70997.00", "signed_cents": -7099700}],
        ["Ropa", "Salidas"],
    )
    assert preds1 == ["Ropa"]
    assert seen_configs[0].tools is not None

    preds2 = await client.categorize_batch(
        [{"description": "Bardito", "date": "2026-12-22", "amount": "-45500.00", "signed_cents": -4550000}],
        ["Ropa", "Salidas"],
    )
    assert preds2 == ["Salidas"]
    # Last call used structured response_schema fallback
    assert seen_configs[-1].response_schema is not None


@pytest.mark.asyncio
async def test_ai_review_1tap_fix_rule_creation_and_weekly_summary(tmp_path: Any) -> None:
    from pathlib import Path

    from mp_bot.bot.app import _job_weekly_summary
    from mp_bot.bot.context import RUNTIME_KEY, BotRuntime
    from mp_bot.bot.formatting import format_period_summary, summarize_firefly_transactions
    from mp_bot.bot.handlers.rules import on_ai_review_callback, send_ai_review_prompts
    from mp_bot.bot.security import PendingStore, RateLimiter
    from mp_bot.core.config import Settings
    from mp_bot.domain.models import LedgerRow
    from mp_bot.storage.ledger import Ledger

    assert isinstance(tmp_path, Path)
    ledger = Ledger(tmp_path / "review.sqlite")
    row_id, _ = ledger.append(
        LedgerRow(
            date="2026-12-22",
            description="Leutthe",
            amount_cents=-7099700,
            category="Compras",
            firefly_id="685",
            sync_status="synced",
        )
    )

    class _ReviewFF:
        def __init__(self) -> None:
            self.updated: list[tuple[str, str]] = []
            self.rules_created: list[tuple[str, str]] = []

        async def list_categories(self) -> list[dict[str, Any]]:
            return [
                {"id": "1", "attributes": {"name": "Ropa"}},
                {"id": "2", "attributes": {"name": "Salidas"}},
            ]

        async def update_transaction_category(self, gid: str, cat: str) -> dict[str, Any]:
            self.updated.append((gid, cat))
            return {}

        async def get_or_create_rule_group(self, title: str) -> dict[str, Any]:
            return {"id": "2", "attributes": {"title": title}}

        async def find_rule_by_title(self, gid: str, title: str) -> dict[str, Any] | None:
            return None

        async def create_keyword_to_category_rule(
            self, gid: str, kw: str, cat: str, title: str | None = None
        ) -> dict[str, Any]:
            self.rules_created.append((kw, cat))
            return {"id": "99", "attributes": {"title": title or f"{kw} -> {cat}"}}

        async def list_transactions(self, start: str, end: str, *, limit: int = 100) -> list[dict[str, Any]]:
            return [
                {
                    "id": "685",
                    "attributes": {
                        "transactions": [
                            {
                                "type": "withdrawal",
                                "amount": "70997.00",
                                "currency_code": "ARS",
                                "category_name": "Ropa",
                                "tags": [],
                            }
                        ]
                    },
                }
            ]

    ff = _ReviewFF()
    settings = Settings(
        bot_token="123:abc",
        allowed_chats=frozenset({111}),
        firefly_url="http://ff",
        firefly_token="tok",
        asset_id=1,
        asset_accounts={"default": 1},
    )
    rt = BotRuntime(
        settings=settings,
        firefly=ff,  # type: ignore[arg-type]
        ledger=ledger,
        sync=None,  # type: ignore[arg-type]
        gemini=None,
        rate_limiter=RateLimiter(min_interval_s=0.0),
        pending_store=PendingStore(ttl_seconds=600.0),
    )

    sent_msgs: list[tuple[str, Any]] = []

    class _FakeMsg:
        def __init__(self, mid: int = 50) -> None:
            self.message_id = mid

        async def reply_text(self, text: str, reply_markup: Any = None) -> _FakeMsg:
            sent_msgs.append((text, reply_markup))
            return _FakeMsg(50 + len(sent_msgs))

    await send_ai_review_prompts(
        rt=rt,
        message=_FakeMsg(),  # type: ignore[arg-type]
        chat_id=111,
        user_id=222,
        review_items=[
            {
                "group_ids": ["685"],
                "description": "Leutthe",
                "norm_key": "leutthe",
                "sign": -1,
                "date": "2026-12-22",
                "amount": "-70997.00",
                "category": "Compras",
                "status": "ai",
            }
        ],
    )
    assert len(sent_msgs) == 1
    first_kb = sent_msgs[0][1]
    edit_cb = first_kb.inline_keyboard[0][1].callback_data
    token = edit_cb.split(":")[2]

    edits: list[str] = []

    class _FakeQuery:
        def __init__(self, data: str) -> None:
            self.data = data
            self.message = SimpleNamespace(message_id=51)

        async def answer(self, text: str = "", show_alert: bool = False) -> None:
            return None

        async def edit_message_text(self, text: str, **kwargs: Any) -> None:
            edits.append(text)

    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={RUNTIME_KEY: rt}), bot=None)

    # 1. Tap "set" to Ropa (index 0)
    upd_set = SimpleNamespace(
        callback_query=_FakeQuery(f"air:set:{token}:0"),
        effective_chat=SimpleNamespace(id=111),
        effective_user=SimpleNamespace(id=222),
    )
    await on_ai_review_callback(upd_set, ctx)  # type: ignore[arg-type]
    assert ("685", "Ropa") in ff.updated
    updated_row = ledger.get_by_id(row_id)
    assert updated_row is not None and updated_row.category == "Ropa"
    assert ledger.get_cached_merchant_category("leutthe", -1) == "Ropa"

    # 2. Tap "mkrule" to persist Firefly rule
    upd_rule = SimpleNamespace(
        callback_query=_FakeQuery(f"air:mkrule:{token}:0"),
        effective_chat=SimpleNamespace(id=111),
        effective_user=SimpleNamespace(id=222),
    )
    await on_ai_review_callback(upd_rule, ctx)  # type: ignore[arg-type]
    assert ("leutthe", "Ropa") in ff.rules_created
    assert any("Regla guardada" in e for e in edits)

    # 3. Firefly summary helper + weekly summary job
    summary = summarize_firefly_transactions(await ff.list_transactions("2026-12-16", "2026-12-22"))
    assert summary["ARS"]["expenses_cents"] == 7099700
    assert summary["ARS"]["by_category"]["Ropa"] == 7099700
    rendered = format_period_summary("semana", "2026-12-16", "2026-12-22", summary, prev_summary_data=summary)
    assert "(+0% vs anterior)" in rendered

    bot_sent: list[tuple[int, str]] = []

    class _FakeBot:
        async def send_message(self, chat_id: int, text: str, parse_mode: Any = None) -> None:
            bot_sent.append((chat_id, text))

    job_ctx = SimpleNamespace(
        application=SimpleNamespace(bot_data={RUNTIME_KEY: rt}),
        bot=_FakeBot(),
    )
    await _job_weekly_summary(job_ctx)  # type: ignore[arg-type]
    assert len(bot_sent) == 1
    assert bot_sent[0][0] == 111
    assert "Ropa" in bot_sent[0][1]
