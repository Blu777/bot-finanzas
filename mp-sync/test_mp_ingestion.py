"""Tests para clasificacion deterministica, deduplicacion por operation_id e ingesta JSON MP."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from firefly_import import import_mp_json_file
from import_mp_json import run_batch_import
from mp_classifier import classify_mp_movement
from nl_expense import Ledger


def test_non_operative_rules() -> None:
    cases = [
        ("Transferencia enviada Bull Market Brokers Sa", -25000000, "inversion", "Inversiones", False),
        ("Dinero reservado Pc", -25000000, "movimiento_reserva", "Reserva / Cuenta Propia", False),
        ("Dinero retirado Pc", 17000000, "movimiento_reserva", "Reserva / Cuenta Propia", False),
        ("Transferencia enviada Tiago, natale", -5000000, "transferencia_propia", "Reserva / Cuenta Propia", False),
        ("Transferencia recibida NATALE TIAGO", 108677059, "transferencia_propia", "Reserva / Cuenta Propia", False),
        ("Transferencia recibida TIAGO NATALE", 1000000, "transferencia_propia", "Reserva / Cuenta Propia", False),
        ("Rendimientos", 24420, "ingreso_rendimientos", "Rendimientos", False),
        ("Venta de dólar MEP", 639003, "ingreso_inversion", "Inversiones", False),
    ]
    for desc, cents, exp_flujo, exp_cat, exp_op in cases:
        res = classify_mp_movement(desc, cents)
        assert res.tipo_flujo == exp_flujo, (desc, res)
        assert res.categoria == exp_cat, (desc, res)
        assert res.es_gasto_operativo is exp_op, (desc, res)
        assert res.matched_rule, (desc, res)


def test_deterministic_merchant_rules() -> None:
    cases = [
        ("Transferencia enviada Pulvirenti Tina", "Vivienda", "Alquiler (Pulvirenti Tina)"),
        ("Transferencia enviada pablo hugo rinaldi", "Música", "Luthier (Pablo Hugo Rinaldi)"),
        ("Transferencia enviada Hector Emilio Velandia Mendoza", "Música", "Clases de bajo (Héctor Emilio Velandia Mendoza)"),
        ("Transferencia enviada Pablo Gabriel Goldberg", "Entrenamiento y Deporte", "Gimnasio (Pablo Gabriel Goldberg)"),
        ("Transferencia enviada El Mirador Padel", "Entrenamiento y Deporte", "Pádel (El Mirador Padel)"),
        ("Pago Go*ruizyroca 2_3", "Perfumería y Cuidado Personal", "Perfumería Ruiz Roca"),
        ("Pago en tienda física Farmacity", "Salud y Farmacia", "Farmacia (Farmacity)"),
        ("Transferencia enviada Paloma", "Alimentos y Almacén", "Almacén / Chino del barrio (Paloma)"),
        ("Transferencia enviada MV Pasteleria", "Alimentos y Gastronomía", "Pastelería (MV Pastelería)"),
        ("Transferencia enviada Rincón Natural", "Alimentos y Almacén", "Dietética / Almacén natural (Rincón Natural)"),
        ("Transferencia enviada Rincon Natural", "Alimentos y Almacén", "Dietética / Almacén natural (Rincón Natural)"),
        ("Transferencia enviada Supermercado", "Alimentos y Almacén", "Supermercado"),
        ("Pago en tienda física Carrefour", "Alimentos y Almacén", "Supermercado"),
        ("Pago con QR Dall Italia", "Alimentos y Gastronomía", "Gastronomía / Heladería"),
        ("Pago con QR Portico Heladeria", "Alimentos y Gastronomía", "Gastronomía / Heladería"),
        ("Recarga de transporte SUBE", "Transporte", "Transporte público (SUBE / Subte)"),
        ("Pago de transporte EMOVA SUBTE", "Transporte", "Transporte público (SUBE / Subte)"),
        ("Pago Tuenti", "Servicios y Suscripciones", "Telefonía móvil (Tuenti)"),
        ("Pago Dlocal Argentina SA", "Servicios y Suscripciones", "Servicio / suscripción digital (dLocal)"),
        ("Pago con QR NS-MEDRANO", "Comercios y Varios", "Comercio QR a confirmar (NS-MEDRANO)"),
    ]
    for desc, exp_cat, exp_label in cases:
        res = classify_mp_movement(desc, -100000)
        assert res.tipo_flujo == "gasto_consumo", (desc, res)
        assert res.categoria == exp_cat, (desc, res)
        assert res.etiqueta_normalizada == exp_label, (desc, res)
        assert res.es_gasto_operativo is True, (desc, res)


def test_p2p_fallback_and_unmapped() -> None:
    outflow = classify_mp_movement("Transferencia enviada Silvia Farias", -800000)
    assert outflow.tipo_flujo == "transferencia_terceros"
    assert outflow.categoria == "Transferencias a Terceros"
    assert outflow.es_gasto_operativo is True

    inflow = classify_mp_movement("Transferencia recibida Ainara Martina", 1000000)
    assert inflow.tipo_flujo == "ingreso_terceros"
    assert inflow.categoria == "Ingresos / Reembolsos"
    assert inflow.es_gasto_operativo is False

    unmapped = classify_mp_movement("Pago en tienda física Calle Roy SRL", -1400000)
    assert unmapped.matched_rule == ""
    assert unmapped.categoria == ""


def test_operation_id_dedup_and_same_day_movements() -> None:
    payload = {
        "meta": {"moneda": "ARS"},
        "movimientos": [
            {
                "fecha": "2026-11-20",
                "operation_id": "190665092422",
                "descripcion_original": "Recarga de transporte SUBE",
                "monto": -5000.0,
                "direccion": "outflow",
                "cuenta_origen": "Mercado Pago ARS",
            },
            {
                "fecha": "2026-11-20",
                "operation_id": "190665027622",
                "descripcion_original": "Recarga de transporte SUBE",
                "monto": -5000.0,
                "direccion": "outflow",
                "cuenta_origen": "Mercado Pago ARS",
            },
            {
                "fecha": "2026-11-03",
                "operation_id": "186524957929",
                "descripcion_original": "Transferencia enviada Bull Market Brokers Sa",
                "monto": -250000.0,
                "direccion": "outflow",
            },
        ],
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        json_path = Path(tmpdir) / "mp_sample.json"
        db_path = Path(tmpdir) / "ledger.sqlite"
        json_path.write_text(json.dumps(payload), encoding="utf-8")

        ledger = Ledger(db_path)
        res1 = import_mp_json_file(json_path, ledger=ledger)
        assert res1.total == 3
        assert res1.created == 3
        assert res1.skipped == 0
        assert res1.errors == 0

        # Re-importar debe deduplicar por operation_id sin crear duplicados
        res2 = import_mp_json_file(json_path, ledger=ledger)
        assert res2.total == 3
        assert res2.created == 0
        assert res2.skipped == 3
        assert res2.errors == 0

        rows = ledger._read_all()
        assert len(rows) == 3
        assert all(r.account == "Mercado Pago ARS" for r in rows)
        bull = ledger.find_by_operation_id("186524957929")
        assert bull is not None
        assert bull.tipo_flujo == "inversion"
        assert bull.es_gasto_operativo is False
        assert bull.category == "Inversiones"


def test_real_noviembre_json_if_present() -> None:
    downloads_json = Path.home() / "Downloads" / "movimientos_mp_noviembre_2026.json"
    if not downloads_json.exists():
        print("SKIP test_real_noviembre_json_if_present (archivo no encontrado)")
        return
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "noviembre.sqlite"
        res1 = run_batch_import(downloads_json, ledger_path=db_path, local_only=True)
        assert res1.total == 113
        assert res1.created == 113
        assert res1.errors == 0
        res2 = run_batch_import(downloads_json, ledger_path=db_path, local_only=True)
        assert res2.created == 0
        assert res2.skipped == 113


def test_money_parsing_and_retry_recovery() -> None:
    import sqlite3
    from money_utils import parse_amount_to_cents
    from nl_expense import LedgerRow

    assert parse_amount_to_cents("100.50 USD") == 10050
    assert parse_amount_to_cents("150,5") == 15050
    assert parse_amount_to_cents("1.500") == 150000
    assert parse_amount_to_cents("0.500") == 50
    assert parse_amount_to_cents("1.250,50 ARS") == 125050
    assert parse_amount_to_cents("15.5k") == 1550000

    # Test _backfill_fingerprints with duplicate legacy rows does not crash
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "legacy.sqlite"
        conn = sqlite3.connect(db_path)
        conn.execute(
            """
            CREATE TABLE ledger_entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                description TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL DEFAULT '',
                account TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'ARS',
                tx_type TEXT NOT NULL DEFAULT 'gasto',
                source TEXT NOT NULL DEFAULT 'bot',
                firefly_id TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("INSERT INTO ledger_entries (date, description, amount) VALUES ('2026-11-01', 'Cafe', -1000)")
        conn.execute("INSERT INTO ledger_entries (date, description, amount) VALUES ('2026-11-01', 'Cafe', -1000)")
        conn.commit()
        conn.close()

        ledger = Ledger(db_path)
        assert len(ledger._read_all()) == 2

    # Test retry_sync recovers 'failed' entries via transaction_exists without duplicate POST
    class _FakeFirefly:
        def __init__(self, existing_ext: set[str]):
            self.existing_ext = existing_ext
            self.created_payloads: list[dict] = []

        def transaction_exists(self, ext_id: str) -> bool:
            return ext_id in self.existing_ext

        def create_transaction(self, payload: dict) -> dict:
            self.created_payloads.append(payload)
            return {"data": {"id": str(len(self.created_payloads) + 100)}}

    with tempfile.TemporaryDirectory() as tmpdir:
        ledger = Ledger(Path(tmpdir) / "retry.sqlite")
        r1 = LedgerRow(date="2026-11-05", description="Pago A", amount_cents=-50000, operation_id="op1", sync_status="failed")
        r2 = LedgerRow(date="2026-11-06", description="Pago B", amount_cents=-70000, operation_id="op2", sync_status="failed")
        ledger.append(r1)
        ledger.append(r2)

        ff = _FakeFirefly(existing_ext={"mp-op1"})
        ok, failed = ledger.retry_sync(ff, asset_id=1)
        assert ok == 2 and failed == 0
        assert len(ff.created_payloads) == 1
        assert ff.created_payloads[0]["transactions"][0]["external_id"] == "mp-op2"
        assert ledger.stats()["unsynced"] == 0


def test_format_balances() -> None:
    from telegram_bot import _format_balances

    accounts = [
        {"id": "1", "attributes": {"name": "Mercado Pago ARS", "active": True, "current_balance": "162719.17", "currency_code": "ARS"}},
        {"id": "2", "attributes": {"name": "Banco", "active": True, "current_balance": "50000.00", "currency_code": "ARS"}},
        {"id": "3", "attributes": {"name": "Ahorros USD", "active": True, "current_balance": "250.50", "currency_code": "USD"}},
        {"id": "4", "attributes": {"name": "Cuenta vieja", "active": False, "current_balance": "9999.00", "currency_code": "ARS"}},
    ]
    out = _format_balances(accounts)
    assert "Mercado Pago ARS: $162,719.17" in out
    assert "Banco: $50,000.00" in out
    assert "Ahorros USD: US$250.50" in out
    assert "Cuenta vieja" not in out
    assert "Total ARS: $212,719.17" in out
    assert "Total USD: US$250.50" in out


if __name__ == "__main__":
    test_non_operative_rules()
    test_deterministic_merchant_rules()
    test_p2p_fallback_and_unmapped()
    test_operation_id_dedup_and_same_day_movements()
    test_money_parsing_and_retry_recovery()
    test_format_balances()
    test_real_noviembre_json_if_present()
    print("All mp ingestion tests passed!")
