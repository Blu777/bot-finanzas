"""Tests for SQLite Ledger repository, legacy migrations, dedup, and period summaries."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from mp_bot.domain.models import LedgerRow
from mp_bot.storage.ledger import Ledger


def test_legacy_v1_migration_with_duplicates_and_rounding(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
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
    # Duplicate legacy rows + tricky float rounding (1.005 -> 101 cents with ROUND_HALF_UP)
    conn.execute("INSERT INTO ledger_entries (date, description, amount) VALUES ('2026-11-01', 'Cafe', -10.00)")
    conn.execute("INSERT INTO ledger_entries (date, description, amount) VALUES ('2026-11-01', 'Cafe', -10.00)")
    conn.execute("INSERT INTO ledger_entries (date, description, amount) VALUES ('2026-11-02', 'Ajuste', 1.005)")
    conn.commit()
    conn.close()

    ledger = Ledger(db_path)
    rows = ledger.read_all()
    assert len(rows) == 3
    assert rows[0].amount_cents == -1000
    assert rows[2].amount_cents == 101
    assert rows[0].tx_fingerprint != rows[1].tx_fingerprint
    assert all(r.idempotency_key for r in rows)


def test_ledger_atomic_dedup_and_delete_by_id(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "ledger.sqlite")
    r1 = LedgerRow(date="2026-11-10", description="Nafta", amount_cents=-1500000, category="Transporte")
    idx1, ins1 = ledger.append(r1)
    assert ins1 is True and idx1 > 0

    r2 = LedgerRow(date="2026-11-10", description="Nafta", amount_cents=-1500000, category="Otro")
    idx2, ins2 = ledger.append(r2)
    assert ins2 is False and idx2 == idx1

    # Two same-day movements with distinct operation_id must both insert
    op1 = LedgerRow(date="2026-11-10", description="SUBE", amount_cents=-500000, operation_id="op-1")
    op2 = LedgerRow(date="2026-11-10", description="SUBE", amount_cents=-500000, operation_id="op-2")
    assert ledger.append(op1)[1] is True
    assert ledger.append(op2)[1] is True
    assert ledger.append(op1)[1] is False

    removed = ledger.delete_by_id(idx1)
    assert removed is not None and removed.description == "Nafta"
    assert ledger.get_by_id(idx1) is None


def test_summary_by_period_separates_operative_and_currency(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "summary.sqlite")
    entries = [
        LedgerRow(date="2026-11-05", description="Super", amount_cents=-2000000, category="Supermercado", currency="ARS"),
        LedgerRow(date="2026-11-06", description="Uber", amount_cents=-500000, category="Transporte", currency="ARS"),
        LedgerRow(date="2026-11-07", description="Sueldo", amount_cents=10000000, category="Sueldo", tx_type="ingreso", currency="ARS"),
        LedgerRow(
            date="2026-11-08",
            description="Bull Market",
            amount_cents=-5000000,
            category="Inversiones",
            currency="ARS",
            es_gasto_operativo=False,
        ),
        LedgerRow(date="2026-11-09", description="Amazon", amount_cents=-5000, category="Compras online", currency="USD"),
        LedgerRow(date="2026-10-20", description="Mes pasado", amount_cents=-999900, category="Salidas", currency="ARS"),
    ]
    for e in entries:
        ledger.append(e)

    summary = ledger.summary_by_period("2026-11-01", "2026-11-30")
    assert set(summary.keys()) == {"ARS", "USD"}
    assert summary["ARS"]["expenses_cents"] == 2500000
    assert summary["ARS"]["income_cents"] == 10000000
    assert summary["ARS"]["non_operative_cents"] == 5000000
    assert summary["ARS"]["by_category"] == {"Supermercado": 2000000, "Transporte": 500000}
    assert summary["USD"]["expenses_cents"] == 5000


def test_migration_v10_backfills_synced_status_for_legacy_firefly_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy_v6.sqlite"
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
    conn.execute(
        "INSERT INTO ledger_entries (date, description, amount, firefly_id) "
        "VALUES ('2026-11-01', 'Ya sincronizado', -50.0, '12345')"
    )
    conn.execute(
        "INSERT INTO ledger_entries (date, description, amount, firefly_id) "
        "VALUES ('2026-11-02', 'Pendiente real', -25.0, '')"
    )
    conn.commit()
    conn.close()

    ledger = Ledger(db_path)
    rows = ledger.read_all()
    assert rows[0].firefly_id == "12345" and rows[0].sync_status == "synced"
    assert rows[1].firefly_id == "" and rows[1].sync_status == "pending"
    assert ledger.stats()["unsynced"] == 1
    assert [r.description for r in ledger.get_unsynced()] == ["Pendiente real"]


def test_migration_v8_dedups_operation_id_and_v11_v12_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "dup_op.sqlite"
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
            firefly_id TEXT NOT NULL DEFAULT '',
            operation_id TEXT
        )
        """
    )
    conn.execute("INSERT INTO ledger_entries (date, description, amount, operation_id) VALUES ('2026-11-01', 'A', -10.0, 'dup-1')")
    conn.execute("INSERT INTO ledger_entries (date, description, amount, operation_id) VALUES ('2026-11-01', 'B', -20.0, 'dup-1')")
    conn.commit()
    conn.close()

    ledger = Ledger(db_path)
    rows = ledger.read_all()
    assert len(rows) == 2
    assert rows[0].operation_id == "dup-1"
    assert rows[1].operation_id == ""

    with sqlite3.connect(db_path) as check:
        indexes = {r[0] for r in check.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
    assert "idx_ledger_amount_cents_date" in indexes
    assert "idx_ledger_installment_group" in indexes
