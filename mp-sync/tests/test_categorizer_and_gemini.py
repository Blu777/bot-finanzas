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

    def fake_generate_content(*, model: str, contents: Any, config: Any) -> Any:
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

    fake_sdk = SimpleNamespace(models=SimpleNamespace(generate_content=fake_generate_content))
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
        # AI known category
        {"id": "3", "attributes": {"transactions": [{"description": "Kiosco Don Pepe", "amount": "3500.00", "type": "withdrawal", "date": "2026-11-12"}]}},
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
