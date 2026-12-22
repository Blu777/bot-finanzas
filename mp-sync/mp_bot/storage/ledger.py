"""SQLite local ledger repository with WAL mode, atomic deduplication, and period analytics."""
from __future__ import annotations

import csv
import logging
import sqlite3
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from mp_bot.domain.models import ImportBatch, LedgerRow
from mp_bot.domain.money import (
    amount_to_cents,
    cents_to_decimal,
    decimal_to_cents,
    generate_fingerprint,
    generate_idempotency_key,
)
from mp_bot.storage.migrations import apply_schema_and_migrations

log = logging.getLogger(__name__)

_LEDGER_SELECT_COLS = (
    "id, date, description, amount, amount_cents, category, account, "
    "account_dest, currency, tx_type, source, firefly_id, "
    "tx_fingerprint, idempotency_key, sync_status, "
    "operation_id, tipo_flujo, etiqueta_normalizada, es_gasto_operativo, "
    "saldo_posterior_cents, installment_group, installment_current, installment_total"
)

_FILLER = frozenset(
    {
        "transferencia",
        "transferida",
        "recibida",
        "enviada",
        "pago",
        "compra",
        "venta",
        "cobro",
        "devolucion",
        "credito",
        "creditos",
        "debito",
        "cuota",
        "de",
        "del",
        "la",
        "el",
        "los",
        "las",
        "a",
        "al",
        "en",
        "por",
        "con",
        "para",
        "sin",
        "una",
        "uno",
        "un",
        "su",
        "mi",
    }
)


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn"
    )


def _like_escape(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _descriptions_compatible(a: str, b: str) -> bool:
    a_norm = _strip_accents(a.strip().lower())
    b_norm = _strip_accents(b.strip().lower())
    if not a_norm or not b_norm:
        return True
    if a_norm == b_norm or a_norm in b_norm or b_norm in a_norm:
        return True
    sig_a = set(a_norm.split()) - _FILLER
    sig_b = set(b_norm.split()) - _FILLER
    if not sig_a or not sig_b:
        return True
    only_a = sig_a - sig_b
    only_b = sig_b - sig_a
    return not (only_a and only_b)


class Ledger:
    """SQLite local source of truth.

    Compatible with LOCAL_LEDGER_CSV: if given '/data/ledger.csv', opens
    '/data/ledger.sqlite' and migrates legacy CSV rows if the DB is empty.
    """

    def __init__(self, path: str | Path):
        requested = Path(path)
        self.legacy_csv_path = requested if requested.suffix.lower() == ".csv" else None
        self.path = (
            requested.with_suffix(".sqlite")
            if requested.suffix.lower() == ".csv"
            else requested
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()
        self._migrate_legacy_csv()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._db() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            apply_schema_and_migrations(conn)

    def checkpoint(self) -> None:
        """Consolidate WAL file cleanly before shutdown."""
        try:
            with self._db() as conn:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error as exc:
            log.debug("WAL checkpoint omitido: %s", exc)

    @staticmethod
    def _row_to_ledger_row(row: sqlite3.Row) -> LedgerRow:
        amount_cents = row["amount_cents"]
        if amount_cents is None:
            try:
                amount_cents = decimal_to_cents(Decimal(str(row["amount"] or 0)))
            except InvalidOperation:
                amount_cents = 0

        tx_type = (row["tx_type"] or "").strip()
        if not tx_type:
            tx_type = "ingreso" if amount_cents > 0 else "gasto"

        return LedgerRow(
            date=(row["date"] or "").strip(),
            description=(row["description"] or "").strip(),
            amount_cents=int(amount_cents),
            category=(row["category"] or "").strip(),
            account=(row["account"] or "").strip(),
            account_dest=(row["account_dest"] or "").strip(),
            currency=(row["currency"] or "ARS").strip().upper(),
            tx_type=tx_type,
            source=(row["source"] or "manual").strip(),
            firefly_id=(row["firefly_id"] or "").strip(),
            _row_index=int(row["id"]),
            tx_fingerprint=(row["tx_fingerprint"] or "").strip(),
            idempotency_key=(row["idempotency_key"] or "").strip(),
            sync_status=(row["sync_status"] or "pending").strip(),
            operation_id=(row["operation_id"] or "").strip(),
            tipo_flujo=(row["tipo_flujo"] or "").strip(),
            etiqueta_normalizada=(row["etiqueta_normalizada"] or "").strip(),
            es_gasto_operativo=(
                bool(row["es_gasto_operativo"])
                if row["es_gasto_operativo"] is not None
                else True
            ),
            saldo_posterior_cents=row["saldo_posterior_cents"],
            installment_group=(row["installment_group"] or "").strip(),
            installment_current=int(row["installment_current"] or 0),
            installment_total=int(row["installment_total"] or 0),
        )

    def _migrate_legacy_csv(self) -> None:
        if self.legacy_csv_path is None or not self.legacy_csv_path.exists():
            return
        with self._db() as conn:
            count = conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
            if count:
                return
            rows = []
            with self.legacy_csv_path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    try:
                        amt_cents = amount_to_cents(row.get("amount") or "0")
                    except ValueError:
                        amt_cents = 0
                    date_str = (row.get("date") or "").strip()
                    desc_str = (row.get("description") or "").strip()
                    currency = (row.get("currency") or row.get("moneda") or "ARS").strip().upper()
                    fingerprint = generate_fingerprint(
                        date_str, amt_cents, desc_str, currency=currency
                    )
                    idempotency_key = generate_idempotency_key(
                        date_str, amt_cents, desc_str, currency=currency
                    )
                    rows.append(
                        (
                            date_str,
                            desc_str,
                            float(cents_to_decimal(amt_cents)),
                            amt_cents,
                            (row.get("category") or "").strip(),
                            (row.get("account") or row.get("cuenta") or "").strip(),
                            currency,
                            (
                                row.get("tx_type")
                                or row.get("tipo")
                                or ("ingreso" if amt_cents > 0 else "gasto")
                            ).strip(),
                            (row.get("source") or "manual").strip(),
                            (row.get("firefly_id") or "").strip(),
                            fingerprint,
                            idempotency_key,
                        )
                    )
            if rows:
                conn.executemany(
                    """
                    INSERT OR IGNORE INTO ledger_entries
                    (date, description, amount, amount_cents, category, account, currency,
                     tx_type, source, firefly_id, tx_fingerprint, idempotency_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                log.info(
                    "Migradas %d filas de %s a %s", len(rows), self.legacy_csv_path, self.path
                )

    def stats(self) -> dict[str, int]:
        with self._db() as conn:
            entry_count = conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0]
            unsynced = conn.execute(
                "SELECT COUNT(*) FROM ledger_entries "
                "WHERE sync_status IN ('pending', 'failed') "
                "AND (firefly_id IS NULL OR firefly_id = '')"
            ).fetchone()[0]
            import_count = conn.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0]
            import_errors = conn.execute(
                "SELECT COUNT(*) FROM import_rows WHERE status = 'error'"
            ).fetchone()[0]
            return {
                "entries": int(entry_count),
                "unsynced": int(unsynced),
                "imports": int(import_count),
                "import_errors": int(import_errors),
            }

    def get_unsynced(self, limit: int = 50) -> list[LedgerRow]:
        with self._db() as conn:
            rows = conn.execute(
                f"""
                SELECT {_LEDGER_SELECT_COLS}
                FROM ledger_entries
                WHERE sync_status IN ('pending', 'failed')
                  AND (firefly_id IS NULL OR firefly_id = '')
                ORDER BY CASE WHEN sync_status = 'pending' THEN 0 ELSE 1 END, id ASC
                LIMIT ?
                """,
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [self._row_to_ledger_row(row) for row in rows]

    def get_by_id(self, row_id: int) -> LedgerRow | None:
        with self._db() as conn:
            row = conn.execute(
                f"SELECT {_LEDGER_SELECT_COLS} FROM ledger_entries WHERE id = ?",
                (row_id,),
            ).fetchone()
        return self._row_to_ledger_row(row) if row is not None else None

    def get_last(self) -> LedgerRow | None:
        with self._db() as conn:
            row = conn.execute(
                f"SELECT {_LEDGER_SELECT_COLS} FROM ledger_entries ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return self._row_to_ledger_row(row) if row is not None else None

    def recent_entries(self, limit: int = 5) -> list[LedgerRow]:
        with self._db() as conn:
            rows = conn.execute(
                f"""
                SELECT {_LEDGER_SELECT_COLS}
                FROM ledger_entries
                ORDER BY id DESC
                LIMIT ?
                """,
                (max(1, min(limit, 50)),),
            ).fetchall()
        return [self._row_to_ledger_row(row) for row in rows]

    def search_entries(self, term: str, limit: int = 10) -> list[LedgerRow]:
        needle = f"%{_like_escape(term.strip())}%"
        with self._db() as conn:
            rows = conn.execute(
                f"""
                SELECT {_LEDGER_SELECT_COLS}
                FROM ledger_entries
                WHERE description LIKE ? ESCAPE '\\'
                   OR category LIKE ? ESCAPE '\\'
                   OR firefly_id LIKE ? ESCAPE '\\'
                   OR operation_id LIKE ? ESCAPE '\\'
                   OR etiqueta_normalizada LIKE ? ESCAPE '\\'
                ORDER BY id DESC
                LIMIT ?
                """,
                (needle, needle, needle, needle, needle, max(1, min(limit, 30))),
            ).fetchall()
        return [self._row_to_ledger_row(row) for row in rows]

    def search_import_rows(self, term: str, limit: int = 10) -> list[LedgerRow]:
        needle = f"%{_like_escape(term.strip())}%"
        with self._db() as conn:
            rows = conn.execute(
                """
                SELECT id, date, description, amount, amount_cents, external_id, status
                FROM import_rows
                WHERE description LIKE ? ESCAPE '\\' OR external_id LIKE ? ESCAPE '\\'
                ORDER BY id DESC
                LIMIT ?
                """,
                (needle, needle, max(1, min(limit, 30))),
            ).fetchall()
        out: list[LedgerRow] = []
        for row in rows:
            cents = row["amount_cents"]
            if cents is None:
                cents = decimal_to_cents(Decimal(str(row["amount"] or 0)))
            out.append(
                LedgerRow(
                    date=(row["date"] or "").strip(),
                    description=(row["description"] or "").strip(),
                    amount_cents=int(cents),
                    category=(row["status"] or "import").strip(),
                    source="import",
                    firefly_id=(row["external_id"] or "").strip(),
                    _row_index=int(row["id"]),
                )
            )
        return out

    def summary_by_period(self, start_date: str, end_date: str) -> dict[str, dict[str, Any]]:
        """Aggregate expenses, income, and non-operative flows by currency and category."""
        with self._db() as conn:
            rows = conn.execute(
                f"""
                SELECT {_LEDGER_SELECT_COLS}
                FROM ledger_entries
                WHERE date >= ? AND date <= ?
                ORDER BY date ASC, id ASC
                """,
                (start_date, end_date),
            ).fetchall()

        by_currency: dict[str, dict[str, Any]] = {}
        for raw in rows:
            entry = self._row_to_ledger_row(raw)
            curr = entry.currency or "ARS"
            bucket = by_currency.setdefault(
                curr,
                {
                    "expenses_cents": 0,
                    "income_cents": 0,
                    "non_operative_cents": 0,
                    "by_category": {},
                    "count": 0,
                },
            )
            bucket["count"] += 1
            if entry.tx_type == "transferencia" or not entry.es_gasto_operativo:
                if entry.amount_cents < 0:
                    bucket["non_operative_cents"] += abs(entry.amount_cents)
                elif entry.tx_type == "ingreso":
                    bucket["income_cents"] += entry.amount_cents
                continue
            if entry.amount_cents < 0:
                abs_cents = abs(entry.amount_cents)
                bucket["expenses_cents"] += abs_cents
                cat = entry.category or "Sin categoria"
                bucket["by_category"][cat] = bucket["by_category"].get(cat, 0) + abs_cents
            elif entry.amount_cents > 0:
                bucket["income_cents"] += entry.amount_cents
        return by_currency

    def create_import(self, filename: str, source_format: str = "") -> ImportBatch:
        with self._db() as conn:
            cur = conn.execute(
                "INSERT INTO import_batches (filename, source_format) VALUES (?, ?)",
                (filename, source_format),
            )
            if cur.lastrowid is None:
                raise RuntimeError("SQLite no devolvio lastrowid al crear import_batches")
            return ImportBatch(id=int(cur.lastrowid), filename=filename)

    def finish_import(
        self, import_id: int, *, total: int, created: int, skipped: int, errors: int
    ) -> None:
        status = "error" if errors and not created else "partial" if errors else "ok"
        with self._db() as conn:
            conn.execute(
                """
                UPDATE import_batches
                SET status = ?, total = ?, created = ?, skipped = ?, errors = ?,
                    finished_at = CURRENT_TIMESTAMP
                WHERE id = ?
                """,
                (status, total, created, skipped, errors, import_id),
            )

    def record_import_row(
        self,
        import_id: int,
        row_no: int,
        row: dict[str, Any],
        *,
        status: str,
        error: str = "",
    ) -> None:
        cents = 0
        if row.get("Amount_Cents") is not None:
            cents = int(row["Amount_Cents"])
        else:
            try:
                cents = amount_to_cents(row.get("Amount"))
            except ValueError:
                cents = 0
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO import_rows
                (import_id, row_no, external_id, date, description, amount, amount_cents, status, error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    import_id,
                    row_no,
                    str(row.get("External_ID") or row.get("Operation_ID") or "").strip(),
                    str(row.get("Date") or "").strip(),
                    str(row.get("Description") or "").strip(),
                    float(cents_to_decimal(cents)),
                    cents,
                    status,
                    error[:500],
                ),
            )

    def record_operation(
        self,
        operation_type: str,
        *,
        row: LedgerRow | None = None,
        external_id: str = "",
        status: str = "ok",
        message: str = "",
        chat_id: int | None = None,
        user_id: int | None = None,
        username: str = "",
    ) -> None:
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO ledger_operations
                (operation_type, ledger_entry_id, external_id, description, amount, amount_cents,
                 status, message, chat_id, user_id, username)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    operation_type,
                    row._row_index if row else None,
                    external_id,
                    row.description if row else "",
                    float(cents_to_decimal(row.amount_cents)) if row else None,
                    row.amount_cents if row else None,
                    status,
                    message[:500],
                    chat_id,
                    user_id,
                    username[:50] if username else "",
                ),
            )

    def read_all(self) -> list[LedgerRow]:
        with self._db() as conn:
            rows = conn.execute(
                f"SELECT {_LEDGER_SELECT_COLS} FROM ledger_entries ORDER BY id"
            ).fetchall()
        return [self._row_to_ledger_row(row) for row in rows]

    # Backward-compatible private alias
    _read_all = read_all

    def find_by_operation_id(self, operation_id: str) -> LedgerRow | None:
        op_id = (operation_id or "").strip()
        if not op_id:
            return None
        with self._db() as conn:
            row = conn.execute(
                f"SELECT {_LEDGER_SELECT_COLS} FROM ledger_entries WHERE operation_id = ? LIMIT 1",
                (op_id,),
            ).fetchone()
        return self._row_to_ledger_row(row) if row is not None else None

    def find_by_installment_group(self, group_id: str) -> list[LedgerRow]:
        gid = (group_id or "").strip()
        if not gid:
            return []
        with self._db() as conn:
            rows = conn.execute(
                f"SELECT {_LEDGER_SELECT_COLS} FROM ledger_entries "
                "WHERE installment_group = ? ORDER BY installment_current ASC, id ASC",
                (gid,),
            ).fetchall()
        return [self._row_to_ledger_row(r) for r in rows]

    def find_match(
        self,
        amount_cents: int,
        date_str: str,
        *,
        tolerance_days: int = 1,
        description: str = "",
        currency: str = "",
    ) -> LedgerRow | None:
        try:
            target = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
        except ValueError:
            return None
        date_lo = (target - timedelta(days=tolerance_days)).isoformat()
        date_hi = (target + timedelta(days=tolerance_days)).isoformat()
        with self._db() as conn:
            rows = conn.execute(
                f"""
                SELECT {_LEDGER_SELECT_COLS}
                FROM ledger_entries
                WHERE amount_cents = ?
                  AND date BETWEEN ? AND ?
                ORDER BY date
                """,
                (amount_cents, date_lo, date_hi),
            ).fetchall()
        if not rows:
            return None
        candidates: list[tuple[int, LedgerRow]] = []
        for row in rows:
            r = self._row_to_ledger_row(row)
            if currency and r.currency.upper() != currency.upper():
                continue
            try:
                rd = datetime.strptime(r.date[:10], "%Y-%m-%d").date()
            except ValueError:
                continue
            candidates.append((abs((rd - target).days), r))
        if not candidates:
            return None
        if description:
            compatible = [
                (d, r) for d, r in candidates if _descriptions_compatible(description, r.description)
            ]
            if not compatible:
                return None
            candidates = compatible
        candidates.sort(key=lambda t: t[0])
        return candidates[0][1]

    def append(self, row: LedgerRow) -> tuple[int, bool]:
        """Atomic insert with duplicate prevention via operation_id or fingerprint.

        Returns (row_id, was_inserted).
        """
        op_id = (row.operation_id or "").strip()
        if op_id:
            fingerprint = f"op|{op_id}"
            idempotency_key = f"mp-{op_id}"
            op_id_db: str | None = op_id
        else:
            fingerprint = row.tx_fingerprint or generate_fingerprint(
                row.date, row.amount_cents, row.description, currency=row.currency
            )
            idempotency_key = row.idempotency_key or generate_idempotency_key(
                row.date, row.amount_cents, row.description, currency=row.currency
            )
            op_id_db = None

        with self._db() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO ledger_entries
                (date, description, amount, amount_cents, category, account, account_dest,
                 currency, tx_type, source, firefly_id, tx_fingerprint, idempotency_key,
                 sync_status, operation_id, tipo_flujo, etiqueta_normalizada,
                 es_gasto_operativo, saldo_posterior_cents,
                 installment_group, installment_current, installment_total)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    row.date,
                    row.description,
                    float(cents_to_decimal(row.amount_cents)),
                    row.amount_cents,
                    row.category,
                    row.account,
                    row.account_dest,
                    row.currency,
                    row.tx_type,
                    row.source,
                    row.firefly_id,
                    fingerprint,
                    idempotency_key,
                    row.sync_status,
                    op_id_db,
                    row.tipo_flujo,
                    row.etiqueta_normalizada,
                    1 if row.es_gasto_operativo else 0,
                    row.saldo_posterior_cents,
                    row.installment_group,
                    row.installment_current,
                    row.installment_total,
                ),
            )
            if cur.rowcount and cur.lastrowid:
                row._row_index = int(cur.lastrowid)
                row.tx_fingerprint = fingerprint
                row.idempotency_key = idempotency_key
                row.operation_id = op_id
                return (row._row_index, True)

            if op_id:
                existing = conn.execute(
                    "SELECT id FROM ledger_entries WHERE operation_id = ? OR tx_fingerprint = ?",
                    (op_id, fingerprint),
                ).fetchone()
            else:
                existing = conn.execute(
                    "SELECT id FROM ledger_entries WHERE tx_fingerprint = ?",
                    (fingerprint,),
                ).fetchone()
            if existing:
                return (int(existing["id"]), False)
            return (0, False)

    def update_row(self, row_index: int, **fields: Any) -> None:
        allowed = {
            "date",
            "description",
            "amount",
            "amount_cents",
            "category",
            "account",
            "account_dest",
            "currency",
            "tx_type",
            "source",
            "firefly_id",
            "tx_fingerprint",
            "idempotency_key",
            "sync_status",
            "operation_id",
            "tipo_flujo",
            "etiqueta_normalizada",
            "es_gasto_operativo",
            "saldo_posterior_cents",
            "installment_group",
            "installment_current",
            "installment_total",
        }
        updates = {k: v for k, v in fields.items() if k in allowed}
        if "amount_cents" in updates and "amount" not in updates:
            updates["amount"] = float(cents_to_decimal(int(updates["amount_cents"])))
        if "es_gasto_operativo" in updates and isinstance(updates["es_gasto_operativo"], bool):
            updates["es_gasto_operativo"] = 1 if updates["es_gasto_operativo"] else 0
        if not updates:
            return
        assignments = ", ".join(f"{k} = ?" for k in updates)
        values = [*updates.values(), row_index]
        with self._db() as conn:
            cur = conn.execute(
                f"UPDATE ledger_entries SET {assignments} WHERE id = ?",
                values,
            )
        if cur.rowcount == 0:
            log.warning("update_row: id inexistente %s", row_index)

    def delete_by_id(self, row_id: int) -> LedgerRow | None:
        """Atomically delete a specific ledger entry by ID and return it, or None if missing."""
        with self._db() as conn:
            row = conn.execute(
                f"DELETE FROM ledger_entries WHERE id = ? RETURNING {_LEDGER_SELECT_COLS}",
                (row_id,),
            ).fetchone()
            return self._row_to_ledger_row(row) if row is not None else None

    def delete_last(self) -> LedgerRow | None:
        """Atomically delete the most recent ledger entry and return it, or None if empty."""
        with self._db() as conn:
            row = conn.execute(
                f"DELETE FROM ledger_entries "
                f"WHERE id = (SELECT id FROM ledger_entries ORDER BY id DESC LIMIT 1) "
                f"RETURNING {_LEDGER_SELECT_COLS}"
            ).fetchone()
            return self._row_to_ledger_row(row) if row is not None else None

    def update_category_by_firefly_id(self, firefly_id: str | int, category: str) -> int:
        """Sync a category change from Firefly back into matching local ledger rows."""
        fid = str(firefly_id or "").strip()
        cat = (category or "").strip()
        if not fid or not cat:
            return 0
        with self._db() as conn:
            cur = conn.execute(
                "UPDATE ledger_entries SET category = ? WHERE firefly_id = ?",
                (cat, fid),
            )
            return int(cur.rowcount or 0)

    def get_cached_merchant_category(self, merchant_key: str, sign: int = -1) -> str | None:
        """Look up a previously learned or grounded category for (merchant_key, sign)."""
        key = (merchant_key or "").strip()
        if not key:
            return None
        norm_sign = 1 if sign >= 0 else -1
        with self._db() as conn:
            row = conn.execute(
                "SELECT category FROM merchant_cache WHERE merchant_key = ? AND sign = ?",
                (key, norm_sign),
            ).fetchone()
        if row is None:
            return None
        cat = str(row["category"] or "").strip()
        return cat or None

    def set_cached_merchant_category(
        self,
        merchant_key: str,
        sign: int,
        category: str,
        *,
        source: str = "ai",
    ) -> None:
        """Upsert a learned or grounded category for (merchant_key, sign)."""
        key = (merchant_key or "").strip()
        cat = (category or "").strip()
        if not key or not cat:
            return
        norm_sign = 1 if sign >= 0 else -1
        with self._db() as conn:
            conn.execute(
                """
                INSERT INTO merchant_cache (merchant_key, sign, category, source, hits, updated_at)
                VALUES (?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
                ON CONFLICT(merchant_key, sign) DO UPDATE SET
                    category = excluded.category,
                    source = excluded.source,
                    hits = merchant_cache.hits + 1,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (key, norm_sign, cat, (source or "ai").strip()[:30]),
            )
