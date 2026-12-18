"""Tests for rule parser, hybrid LLM currency preservation, MP classifier, and CSV/JSON importer."""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from mp_bot.domain.models import ParsedExpense
from mp_bot.parser.mp_classifier import classify_mp_movement, load_custom_rules
from mp_bot.parser.pipeline import parse_expenses_async
from mp_bot.services.importer import (
    _normalize_date,
    import_csv_file_async,
    import_mp_json_file_async,
    load_mp_json_rows,
    sanitize_csv_cell,
)
from mp_bot.storage.ledger import Ledger


class _FakeLLM:
    def __init__(self, category: str = "Compras online", currency: str = "ARS"):
        self.category = category
        self.currency = currency
        self.calls = 0

    async def parse_text_expense(
        self,
        text: str,
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
    ) -> ParsedExpense:
        self.calls += 1
        return ParsedExpense(
            amount_cents=-12000,
            description="Teclado Mecanico",
            category=self.category,
            date=today.isoformat(),
            account="MP",
            currency=default_currency,
        )


@pytest.mark.asyncio
async def test_rule_parser_and_llm_preserves_usd_currency() -> None:
    llm = _FakeLLM(category="Tecnologia")
    # '120 usd teclado' has USD currency but no matching rule-based category -> LLM enriches category
    res = await parse_expenses_async(
        "120 usd teclado mecanico",
        llm_client=llm,
        categories=["Supermercado", "Tecnologia"],
        account_aliases=["MP", "Banco"],
        today=date(2026, 11, 20),
        default_currency="ARS",
    )
    assert llm.calls == 1
    assert len(res.transactions) == 1
    tx = res.transactions[0]
    assert tx.currency == "USD"
    assert tx.amount_cents == -12000
    assert tx.category == "Tecnologia"


@pytest.mark.asyncio
async def test_rule_parser_skips_llm_when_complete() -> None:
    llm = _FakeLLM()
    res = await parse_expenses_async(
        "ayer 15k nafta banco",
        llm_client=llm,
        categories=["Transporte", "Supermercado"],
        account_aliases=["MP", "Banco"],
        today=date(2026, 11, 20),
        default_currency="ARS",
    )
    assert llm.calls == 0
    assert len(res.transactions) == 1
    tx = res.transactions[0]
    assert tx.amount_cents == -1500000
    assert tx.date == "2026-11-19"
    assert tx.account == "Banco"
    assert tx.category == "Transporte"


@pytest.mark.asyncio
async def test_helado_portico_categorized_as_salidas_not_comida_trabajo() -> None:
    llm = _FakeLLM(category="Comida Trabajo")
    all_cats = [
        "Comida Trabajo",
        "Salidas",
        "Supermercado",
        "Delivery",
        "Compras online",
        "Servicios",
        "Personal",
        "Futbol",
        "Deportes",
        "Regalos",
        "Subscripciones",
        "Bajo",
        "Ferreteria",
    ]
    cases = [
        ("helado portico 8500", "Salidas"),
        ("almuerzo trabajo pollo 7000", "Comida Trabajo"),
        ("facturas trabajo 3500", "Comida Trabajo"),
        ("sala de ensayo 10k", "Bajo"),
        ("clases bajo 25k", "Bajo"),
        ("tomacorriente doble 9000", "Ferreteria"),
        ("pedido amazon 50 usd", "Compras online"),
        ("amazon prime 5000", "Subscripciones"),
        ("rappi sushi 18k", "Delivery"),
        ("cancha futbol 10k", "Futbol"),
        ("factura personal 15k", "Servicios"),
        ("regalo remera juan 25k", "Regalos"),
        ("agua mineral 2000", "Supermercado"),
    ]
    for phrase, expected_cat in cases:
        res = await parse_expenses_async(
            phrase,
            llm_client=llm,
            categories=all_cats,
            account_aliases=["MP", "Banco"],
            today=date(2026, 11, 20),
            default_currency="ARS",
        )
        assert len(res.transactions) == 1, phrase
        assert res.transactions[0].category == expected_cat, (phrase, res.transactions[0].category)
    assert llm.calls == 0


def test_mp_classifier_generic_and_custom_rules_file(tmp_path: Path) -> None:
    # Non-operative generic
    bull = classify_mp_movement("Transferencia enviada Bull Market Brokers Sa", -25000000)
    assert bull.tipo_flujo == "inversion" and bull.es_gasto_operativo is False
    assert bull.categoria == "Inversiones"

    res_pc = classify_mp_movement("Dinero reservado Pc", -6000000)
    assert res_pc.categoria == "Movimientos Internos" and res_pc.es_gasto_operativo is False

    ensayo = classify_mp_movement("Estudio Demo (Sala de ensayo)", -1000000)
    assert ensayo.categoria == "Bajo" and ensayo.es_gasto_operativo is True

    prestamo = classify_mp_movement("Contacto Demo (Prestamo)", -2000000)
    assert prestamo.categoria == "Prestamos" and prestamo.es_gasto_operativo is True

    # External custom rules file
    rules_path = tmp_path / "mp_rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "own_account_patterns": ["juan perez"],
                "rules": [
                    {"patterns": ["alquiler depto"], "category": "Vivienda", "label": "Alquiler"}
                ],
            }
        ),
        encoding="utf-8",
    )
    loaded = load_custom_rules(rules_path)
    assert loaded == 1
    own = classify_mp_movement("Transferencia enviada Juan Perez", -50000)
    assert own.tipo_flujo == "transferencia_propia" and own.es_gasto_operativo is False
    rent = classify_mp_movement("Pago alquiler depto", -30000000)
    assert rent.categoria == "Vivienda" and rent.es_gasto_operativo is True
    # Reset custom rules after test
    load_custom_rules(None)


@pytest.mark.asyncio
async def test_importer_csv_thousands_and_max_rows_and_json_dedup(tmp_path: Path) -> None:
    assert sanitize_csv_cell("=CMD|' /C calc'!A0").startswith("'")
    assert sanitize_csv_cell("Supermercado") == "Supermercado"

    csv_path = tmp_path / "mp.csv"
    csv_path.write_text(
        "Date,Description,Amount,External_ID\n"
        "2026-11-20,Carrefour,-1.500,op-100\n",
        encoding="utf-8",
    )
    ledger = Ledger(tmp_path / "ledger.sqlite")
    res = await import_csv_file_async(csv_path, client=None, ledger=ledger)
    assert res.created == 1 and res.errors == 0
    row = ledger.find_by_operation_id("op-100")
    assert row is not None
    assert row.amount_cents == -150000  # -$1,500.00, NOT -$1.50!

    with pytest.raises(ValueError, match="limite maximo"):
        await import_csv_file_async(csv_path, client=None, ledger=ledger, max_rows=0)

    json_path = tmp_path / "mp.json"
    json_path.write_text(
        json.dumps(
            {
                "meta": {"moneda": "ARS"},
                "movimientos": [
                    {
                        "fecha": "2026-11-20",
                        "operation_id": "9991",
                        "descripcion_original": "Recarga de transporte SUBE",
                        "monto": -5000.0,
                        "direccion": "outflow",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    r1 = await import_mp_json_file_async(json_path, client=None, ledger=ledger)
    r2 = await import_mp_json_file_async(json_path, client=None, ledger=ledger)
    assert r1.created == 1 and r2.created == 0 and r2.skipped == 1


def test_normalize_date_and_json_description_fallbacks(tmp_path: Path) -> None:
    assert _normalize_date("2026-12-11T15:53:00-03:00") == "2026-12-11T15:53:00-03:00"
    assert _normalize_date("2026-12-11 15:53") == "2026-12-11 15:53"
    assert _normalize_date("11/12/2026") == "2026-12-11"
    assert _normalize_date("11-12-2026") == "2026-12-11"

    json_path = tmp_path / "mp_timestamps.json"
    json_path.write_text(
        json.dumps(
            {
                "meta": {"moneda": "ARS"},
                "movimientos": [
                    {
                        "fecha": "2026-12-11T15:53:00-03:00",
                        "operation_id": "op-1",
                        "descripcion_original": "Cafe Martinez",
                        "monto": -4500,
                    },
                    {
                        "fecha": "2026-12-11 18:20",
                        "operation_id": "op-2",
                        "description": "Farmacity",
                        "monto": -8200,
                    },
                    {
                        "fecha": "2026-12-11",
                        "operation_id": "op-3",
                        "descripcion": "Kiosco",
                        "monto": -1500,
                    },
                    {
                        "fecha": "2026-12-11",
                        "operation_id": "op-4",
                        "monto": -1000,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    rows, fmt, _ = load_mp_json_rows(json_path)
    assert fmt == "mercadopago_json"
    assert [r["Date"] for r in rows] == [
        "2026-12-11T15:53:00-03:00",
        "2026-12-11 18:20",
        "2026-12-11",
        "2026-12-11",
    ]
    assert [r["Description"] for r in rows] == [
        "Cafe Martinez",
        "Farmacity",
        "Kiosco",
        "Mercado Pago",
    ]


@pytest.mark.asyncio
async def test_phase1_parser_regressions() -> None:
    today = date(2026, 11, 20)
    cats = ["Supermercado", "Transporte", "Comida Trabajo", "Salidas", "Farmacia", "Servicios", "Alquiler+Expensas"]
    accounts = ["Efectivo", "Mercado Pago", "Banco", "MP"]

    # Decimal comma must NOT split segment into two transactions
    res_dec = await parse_expenses_async(
        "super 1.250,50 efectivo",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert len(res_dec.transactions) == 1
    assert res_dec.transactions[0].amount_cents == -125050
    assert res_dec.transactions[0].account == "Efectivo"
    assert res_dec.transactions[0].category == "Supermercado"

    # Multi-expense comma separator (followed by space) still splits cleanly
    res_multi = await parse_expenses_async(
        "cafe 3000, taxi 5000",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert len(res_multi.transactions) == 2
    assert [t.amount_cents for t in res_multi.transactions] == [-300000, -500000]

    # Installment 2/6 must NOT be parsed as date 2026-06-02
    res_inst = await parse_expenses_async(
        "cuota 2/6 seguro 15000",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert len(res_inst.transactions) == 1
    assert res_inst.transactions[0].date == "2026-11-20"
    assert res_inst.transactions[0].installment_current == 2
    assert res_inst.transactions[0].installment_total == 6

    # Transfer destination with multiple words ("Mercado Pago")
    res_tr = await parse_expenses_async(
        "transferi 50000 de Efectivo a Mercado Pago",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert len(res_tr.transactions) == 1
    assert res_tr.transactions[0].tx_type == "transferencia"
    assert res_tr.transactions[0].account == "Efectivo"
    assert res_tr.transactions[0].account_dest == "Mercado Pago"

    # Income precedence over 'alquiler' + word-boundary 'ayer' + no false 'trabajo' hijack
    res_inc = await parse_expenses_async(
        "cobre alquiler 300k",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert res_inc.transactions[0].tx_type == "ingreso"
    assert res_inc.transactions[0].amount_cents == 30000000

    res_bayer = await parse_expenses_async(
        "farmacia bayer 8000",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert res_bayer.transactions[0].date == "2026-11-20"
    assert res_bayer.transactions[0].category == "Farmacia"

    res_uber = await parse_expenses_async(
        "uber al trabajo 5000",
        llm_client=None,
        categories=cats,
        account_aliases=accounts,
        today=today,
        default_currency="ARS",
    )
    assert res_uber.transactions[0].category == "Transporte"

    # mp_classifier word boundary: "Nivea" must NOT match "vea" -> Supermercado
    assert classify_mp_movement("Pago Nivea Store", -50000).categoria == ""
    assert classify_mp_movement("Pago Supermercado Vea", -50000).categoria == "Supermercado"


def test_load_csv_rows_cp1252_fallback(tmp_path: Path) -> None:
    from mp_bot.services.importer import load_csv_rows

    csv_path = tmp_path / "latin1.csv"
    content = "Date,Description,Amount,External_ID\n2026-11-20,Café Crème,-1500,op-latin-1\n"
    csv_path.write_bytes(content.encode("cp1252"))
    rows, fmt = load_csv_rows(csv_path)
    assert fmt == "canonical"
    assert len(rows) == 1
    assert rows[0]["Description"] == "Café Crème"


@pytest.mark.asyncio
async def test_json_import_deduplicates_against_firefly_history(tmp_path: Path) -> None:
    import httpx
    from mp_bot.clients.firefly import AsyncFireflyClient

    existing_firefly = [
        # 1) Previous JSON import with a DIFFERENT operation_id / external_id
        {
            "id": "626",
            "attributes": {
                "transactions": [
                    {
                        "type": "withdrawal",
                        "date": "2026-12-12T13:01:00-03:00",
                        "amount": "35000.00",
                        "source_id": "1",
                        "destination_id": "99",
                        "description": "Gonzalez Gustavo Federico (Repuestos Auriculares)",
                        "external_id": "mp-mp-dic26-final-05",
                    }
                ]
            },
        },
        # 2) Manual Telegram entry same day, completely different description
        {
            "id": "636",
            "attributes": {
                "transactions": [
                    {
                        "type": "withdrawal",
                        "date": "2026-12-14T18:11:04-03:00",
                        "amount": "8600.00",
                        "source_id": "1",
                        "destination_id": "100",
                        "description": "Fiambreria",
                        "external_id": "3bee8e118bafc68bbd838a5596bff4cf",
                    }
                ]
            },
        },
        # 3) Cross-midnight manual deposit within 12h (23:40 vs next day 08:31)
        {
            "id": "635",
            "attributes": {
                "transactions": [
                    {
                        "type": "deposit",
                        "date": "2026-12-14T08:31:48-03:00",
                        "amount": "22000.00",
                        "source_id": "101",
                        "destination_id": "1",
                        "description": "Prestamo Ainu",
                        "external_id": "a4eccaed0ebc372018a7d80ea448426f",
                    }
                ]
            },
        },
        # 4) Unrelated tx > 12h apart on adjacent day (must NOT block Open Shuk)
        {
            "id": "654",
            "attributes": {
                "transactions": [
                    {
                        "type": "withdrawal",
                        "date": "2026-12-15T14:15:00-03:00",
                        "amount": "3000.00",
                        "source_id": "1",
                        "destination_id": "102",
                        "description": "Luiza Cezar",
                        "external_id": "mp-mp-20261215-1415-01",
                    }
                ]
            },
        },
        # 5) One existing SUBE charge on 2026-12-16 (JSON has TWO real charges)
        {
            "id": "700",
            "attributes": {
                "transactions": [
                    {
                        "type": "withdrawal",
                        "date": "2026-12-16T10:00:00-03:00",
                        "amount": "5000.00",
                        "source_id": "1",
                        "destination_id": "103",
                        "description": "Carga Sube",
                        "external_id": "manual-sube-1",
                    }
                ]
            },
        },
        # 6) Same amount on same day in Efectivo (account 5, NOT Mercado Pago account 1)
        {
            "id": "701",
            "attributes": {
                "transactions": [
                    {
                        "type": "withdrawal",
                        "date": "2026-12-16T12:00:00-03:00",
                        "amount": "2500.00",
                        "source_id": "5",
                        "destination_id": "104",
                        "description": "Kiosco Efectivo",
                        "external_id": "manual-cash-1",
                    }
                ]
            },
        },
    ]

    created_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/transactions":
            return httpx.Response(200, json={"data": existing_firefly})
        if request.method == "GET" and request.url.path == "/api/v1/search/transactions":
            return httpx.Response(200, json={"data": []})
        if request.method == "POST" and request.url.path == "/api/v1/transactions":
            body = json.loads(request.content.decode("utf-8"))
            created_payloads.append(body)
            return httpx.Response(200, json={"data": {"id": str(800 + len(created_payloads))}})
        return httpx.Response(404)

    json_path = tmp_path / "mp_dic.json"
    json_path.write_text(
        json.dumps(
            {
                "meta": {"moneda": "ARS"},
                "movimientos": [
                    # Dup 1: different operation_id, same day/time/amount
                    {
                        "fecha": "2026-12-12T13:01:00-03:00",
                        "operation_id": "mp-20261212-1301-01",
                        "descripcion_original": "Gonzalez Gustavo Federico",
                        "monto": -35000.0,
                    },
                    # Dup 2: manual entry same day, different description
                    {
                        "fecha": "2026-12-14T18:10:00-03:00",
                        "operation_id": "mp-20261214-1810-01",
                        "descripcion_original": "Matias Hernan Fregonese",
                        "monto": -8600.0,
                    },
                    # Dup 3: cross-midnight manual deposit within 12h
                    {
                        "fecha": "2026-12-13T23:40:00-03:00",
                        "operation_id": "mp-20261213-2340-01",
                        "descripcion_original": "Ainara Martina Fernandez Miserizky",
                        "monto": 22000.0,
                    },
                    # New 1: adjacent day > 12h apart with different desc -> MUST be created
                    {
                        "fecha": "2026-12-16T18:26:00-03:00",
                        "operation_id": "mp-20261216-1826-01",
                        "descripcion_original": "Open Shuk",
                        "monto": -3000.0,
                    },
                    # Dup 4 + New 2: TWO SUBE charges on same day, Firefly has 1 -> 1 skipped, 1 created
                    {
                        "fecha": "2026-12-16T10:01:00-03:00",
                        "operation_id": "mp-20261216-1001-01",
                        "descripcion_original": "Recarga SUBE",
                        "monto": -5000.0,
                    },
                    {
                        "fecha": "2026-12-16T10:05:00-03:00",
                        "operation_id": "mp-20261216-1005-01",
                        "descripcion_original": "Recarga SUBE",
                        "monto": -5000.0,
                    },
                    # New 3: same amount on same day, but existing tx is in Efectivo (acct 5) -> MUST be created
                    {
                        "fecha": "2026-12-16T19:13:00-03:00",
                        "operation_id": "mp-20261216-1913-01",
                        "descripcion_original": "Yufang Chen",
                        "monto": -2500.0,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    ledger = Ledger(tmp_path / "ledger.sqlite")
    client = AsyncFireflyClient(
        "http://firefly.test",
        "token",
        transport=httpx.MockTransport(handler),
    )
    try:
        res = await import_mp_json_file_async(
            json_path,
            client=client,
            asset_id=1,
            asset_accounts={"MP": 1, "Efectivo": 5},
            ledger=ledger,
        )
    finally:
        await client.aclose()

    assert res.total == 7
    assert res.skipped == 4
    assert res.created == 3
    assert res.errors == 0
    assert len(res.skipped_details) == 4
    created_descs = [p["transactions"][0]["description"] for p in created_payloads]  # type: ignore[index]
    assert created_descs == ["Open Shuk", "Recarga SUBE", "Yufang Chen"]
