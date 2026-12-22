"""Idempotent, forward-compatible SQLite schema initialization and migrations (v1..v9)."""
from __future__ import annotations

import logging
import sqlite3
from decimal import Decimal, InvalidOperation

from mp_bot.domain.money import (
    decimal_to_cents,
    generate_fingerprint,
    generate_idempotency_key,
)

log = logging.getLogger(__name__)


def _ensure_column(
    conn: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    existing = {
        str(row["name"])
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _backfill_amount_cents(conn: sqlite3.Connection) -> None:
    """Backfill amount_cents from legacy float amount using exact Decimal ROUND_HALF_UP."""
    rows = conn.execute(
        "SELECT id, amount FROM ledger_entries WHERE amount_cents IS NULL"
    ).fetchall()
    for row in rows:
        try:
            cents = decimal_to_cents(Decimal(str(row["amount"] if row["amount"] is not None else 0)))
        except (InvalidOperation, ValueError):
            cents = 0
        conn.execute(
            "UPDATE ledger_entries SET amount_cents = ? WHERE id = ?",
            (cents, row["id"]),
        )
    if rows:
        log.info("Backfilled amount_cents for %d legacy rows", len(rows))


def _deduplicate_and_backfill_fingerprints(conn: sqlite3.Connection) -> None:
    """Ensure every row has a unique non-empty tx_fingerprint before creating unique index."""
    rows = conn.execute(
        "SELECT id, date, amount_cents, description, currency, operation_id, tx_fingerprint "
        "FROM ledger_entries ORDER BY id"
    ).fetchall()
    seen: set[str] = set()
    updated = 0
    for row in rows:
        fp = (row["tx_fingerprint"] or "").strip()
        if not fp:
            op_id = (row["operation_id"] or "").strip()
            if op_id:
                fp = f"op|{op_id}"
            else:
                fp = generate_fingerprint(
                    row["date"] or "",
                    int(row["amount_cents"] or 0),
                    row["description"] or "",
                    currency=row["currency"] or "ARS",
                )
        if fp in seen:
            fp = f"{fp}|legacy#{row['id']}"
        seen.add(fp)
        if fp != (row["tx_fingerprint"] or "").strip():
            conn.execute(
                "UPDATE ledger_entries SET tx_fingerprint = ? WHERE id = ?",
                (fp, row["id"]),
            )
            updated += 1
    if updated:
        log.info("Backfilled/deduplicated fingerprints for %d rows", updated)


def _backfill_idempotency_keys(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        "SELECT id, date, amount_cents, description, currency, operation_id "
        "FROM ledger_entries WHERE idempotency_key IS NULL OR idempotency_key = ''"
    ).fetchall()
    for row in rows:
        op_id = (row["operation_id"] or "").strip()
        key = (
            f"mp-{op_id}"
            if op_id
            else generate_idempotency_key(
                row["date"] or "",
                int(row["amount_cents"] or 0),
                row["description"] or "",
                currency=row["currency"] or "ARS",
            )
        )
        conn.execute(
            "UPDATE ledger_entries SET idempotency_key = ? WHERE id = ?",
            (key, row["id"]),
        )
    if rows:
        log.info("Backfilled idempotency keys for %d rows", len(rows))


def _deduplicate_operation_ids(conn: sqlite3.Connection) -> None:
    """Ensure duplicate legacy operation_ids do not crash unique index creation in v8."""
    rows = conn.execute(
        "SELECT id, operation_id FROM ledger_entries "
        "WHERE operation_id IS NOT NULL AND operation_id != '' ORDER BY id"
    ).fetchall()
    seen: set[str] = set()
    cleared = 0
    for row in rows:
        op_id = str(row["operation_id"]).strip()
        if op_id in seen:
            conn.execute(
                "UPDATE ledger_entries SET operation_id = NULL WHERE id = ?",
                (row["id"],),
            )
            cleared += 1
        else:
            seen.add(op_id)
    if cleared:
        log.warning("Cleared %d duplicate legacy operation_id values before v8 index", cleared)


_SQL_MIGRATIONS: list[tuple[int, str, str]] = [
    (
        2,
        "index on ledger_entries.firefly_id for get_unsynced queries",
        "CREATE INDEX IF NOT EXISTS idx_ledger_firefly_id ON ledger_entries(firefly_id)",
    ),
    (
        3,
        "backfill amount_cents from legacy amount",
        "SELECT 1",  # handled in Python with exact Decimal ROUND_HALF_UP
    ),
    (
        4,
        "backfill tx_fingerprint",
        "SELECT 1",
    ),
    (
        5,
        "backfill idempotency_key",
        "SELECT 1",
    ),
    (
        6,
        "sync_status column ensured",
        "SELECT 1",
    ),
    (
        7,
        "index on sync_status for efficient unsynced queries",
        "CREATE INDEX IF NOT EXISTS idx_ledger_sync_status ON ledger_entries(sync_status)",
    ),
    (
        8,
        "unique index on operation_id for Mercado Pago deduplication",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_operation_id "
        "ON ledger_entries(operation_id) WHERE operation_id IS NOT NULL AND operation_id != ''",
    ),
    (
        9,
        "date+currency index for period summaries and cents columns on audit tables",
        "CREATE INDEX IF NOT EXISTS idx_ledger_date_currency ON ledger_entries(date, currency)",
    ),
    (
        10,
        "backfill sync_status='synced' for legacy rows that already have a firefly_id",
        "UPDATE ledger_entries SET sync_status = 'synced' "
        "WHERE firefly_id IS NOT NULL AND firefly_id != '' "
        "AND (sync_status IS NULL OR sync_status IN ('pending', 'failed'))",
    ),
    (
        11,
        "index on (amount_cents, date) for fast find_match queries",
        "CREATE INDEX IF NOT EXISTS idx_ledger_amount_cents_date "
        "ON ledger_entries(amount_cents, date)",
    ),
    (
        12,
        "index on installment_group for atomic installment group lookups and undo",
        "CREATE INDEX IF NOT EXISTS idx_ledger_installment_group "
        "ON ledger_entries(installment_group) WHERE installment_group != ''",
    ),
    (
        13,
        "merchant_cache table for learned/grounded merchant-to-category mappings",
        "CREATE TABLE IF NOT EXISTS merchant_cache ("
        "merchant_key TEXT NOT NULL, "
        "sign INTEGER NOT NULL DEFAULT -1, "
        "category TEXT NOT NULL, "
        "source TEXT NOT NULL DEFAULT 'ai', "
        "hits INTEGER NOT NULL DEFAULT 1, "
        "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, "
        "PRIMARY KEY (merchant_key, sign))",
    ),
]


def apply_schema_and_migrations(conn: sqlite3.Connection) -> None:
    """Create tables, ensure columns, backfill safely, and apply versioned migrations."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_version (
            version INTEGER PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_entries (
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
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    _ensure_column(conn, "ledger_entries", "account", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_entries", "account_dest", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_entries", "currency", "TEXT NOT NULL DEFAULT 'ARS'")
    _ensure_column(conn, "ledger_entries", "tx_type", "TEXT NOT NULL DEFAULT 'gasto'")
    _ensure_column(conn, "ledger_entries", "amount_cents", "INTEGER")
    _ensure_column(conn, "ledger_entries", "tx_fingerprint", "TEXT")
    _ensure_column(conn, "ledger_entries", "idempotency_key", "TEXT")
    _ensure_column(conn, "ledger_entries", "sync_status", "TEXT DEFAULT 'pending'")
    _ensure_column(conn, "ledger_entries", "operation_id", "TEXT")
    _ensure_column(conn, "ledger_entries", "tipo_flujo", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_entries", "etiqueta_normalizada", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_entries", "es_gasto_operativo", "INTEGER NOT NULL DEFAULT 1")
    _ensure_column(conn, "ledger_entries", "saldo_posterior_cents", "INTEGER")
    _ensure_column(conn, "ledger_entries", "installment_group", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_entries", "installment_current", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "ledger_entries", "installment_total", "INTEGER NOT NULL DEFAULT 0")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ledger_operations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operation_type TEXT NOT NULL,
            ledger_entry_id INTEGER,
            external_id TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            amount REAL,
            status TEXT NOT NULL DEFAULT 'ok',
            message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_operations_created_at ON ledger_operations(created_at)"
    )
    _ensure_column(conn, "ledger_operations", "chat_id", "INTEGER")
    _ensure_column(conn, "ledger_operations", "user_id", "INTEGER")
    _ensure_column(conn, "ledger_operations", "username", "TEXT NOT NULL DEFAULT ''")
    _ensure_column(conn, "ledger_operations", "amount_cents", "INTEGER")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_batches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT NOT NULL,
            source_format TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'processing',
            total INTEGER NOT NULL DEFAULT 0,
            created INTEGER NOT NULL DEFAULT 0,
            skipped INTEGER NOT NULL DEFAULT 0,
            errors INTEGER NOT NULL DEFAULT 0,
            started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_rows (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            import_id INTEGER NOT NULL,
            row_no INTEGER NOT NULL,
            external_id TEXT NOT NULL DEFAULT '',
            date TEXT NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            amount REAL NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            error TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY(import_id) REFERENCES import_batches(id)
        )
        """
    )
    _ensure_column(conn, "import_rows", "amount_cents", "INTEGER")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_import_rows_external_id ON import_rows(external_id)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS category_overrides (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            pattern TEXT NOT NULL UNIQUE,
            category TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    applied = {
        int(row[0]) for row in conn.execute("SELECT version FROM schema_version").fetchall()
    }

    # Gate Python backfills by schema_version so restarts skip full-table scans
    if 3 not in applied:
        _backfill_amount_cents(conn)
    if 4 not in applied:
        _deduplicate_and_backfill_fingerprints(conn)
    if 5 not in applied:
        _backfill_idempotency_keys(conn)
    if 8 not in applied:
        _deduplicate_operation_ids(conn)

    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_amount_date ON ledger_entries(amount, date)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_fingerprint "
        "ON ledger_entries(tx_fingerprint) WHERE tx_fingerprint IS NOT NULL"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ledger_idempotency "
        "ON ledger_entries(idempotency_key) WHERE idempotency_key IS NOT NULL"
    )

    if 1 not in applied:
        conn.execute(
            "INSERT OR IGNORE INTO schema_version (version, description) VALUES (1, 'initial schema')"
        )
    for version, description, sql in _SQL_MIGRATIONS:
        if version not in applied:
            log.info("Aplicando migracion DB v%d: %s", version, description)
            conn.execute(sql)
            conn.execute(
                "INSERT OR IGNORE INTO schema_version (version, description) VALUES (?, ?)",
                (version, description),
            )
