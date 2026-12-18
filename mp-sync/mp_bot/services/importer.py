"""Safe CSV/JSON Mercado Pago importer with row/size limits, formula sanitization, and idempotency."""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError
from mp_bot.core.config import resolve_asset_account_id
from mp_bot.domain.models import ImportResult, LedgerRow
from mp_bot.domain.money import amount_to_cents, cents_to_decimal, decimal_to_cents
from mp_bot.parser.mp_classifier import (
    MPClassification,
    classify_mp_movement,
    map_tipo_flujo_to_tx_type,
)
from mp_bot.services.sync import SyncService
from mp_bot.storage.ledger import Ledger

log = logging.getLogger(__name__)

REQUIRED_COLS = {"Date", "Description", "Amount", "External_ID"}
MP_STATEMENT_COLS = {
    "RELEASE_DATE",
    "TRANSACTION_TYPE",
    "REFERENCE_ID",
    "TRANSACTION_NET_AMOUNT",
}
DEFAULT_MP_ACCOUNT = "Mercado Pago ARS"
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CROSS_MIDNIGHT_MAX_SECONDS = 12 * 3600
_DESC_STOPWORDS = frozenset(
    {
        "pago",
        "con",
        "qr",
        "transferencia",
        "enviada",
        "recibida",
        "de",
        "a",
        "por",
        "el",
        "la",
        "los",
        "las",
        "un",
        "una",
        "al",
        "del",
        "en",
        "y",
        "o",
        "para",
    }
)


@dataclass
class _ExistingFireflyTx:
    group_id: str
    date_day: date
    dt: datetime | None
    has_time: bool
    amount_cents: int
    tx_type: str
    account_id: int | None
    description: str
    external_id: str
    consumed: bool = False


def _parse_date_and_time(raw: str) -> tuple[date | None, datetime | None, bool]:
    text = (raw or "").strip()
    if len(text) < 10:
        return None, None, False
    try:
        day = datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None, None, False
    if len(text) <= 10:
        return day, None, False
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return day, None, False
    if dt.tzinfo is None:
        dt = dt.astimezone()
    has_time = not (dt.hour == 0 and dt.minute == 0 and dt.second == 0)
    return day, dt, has_time


def _descriptions_compatible(desc_a: str, desc_b: str) -> bool:
    a = desc_a.lower().strip()
    b = desc_b.lower().strip()
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    words_a = {w for w in a.split() if len(w) > 3 and w not in _DESC_STOPWORDS}
    words_b = {w for w in b.split() if len(w) > 3 and w not in _DESC_STOPWORDS}
    return bool(words_a and (words_a & words_b))


def _expected_firefly_type(lr: LedgerRow) -> str:
    if lr.tx_type == "transferencia":
        return "transfer"
    return "withdrawal" if lr.amount_cents < 0 else "deposit"


async def _load_existing_firefly_txs(
    client: AsyncFireflyClient,
    rows: list[dict[str, Any]],
) -> list[_ExistingFireflyTx] | None:
    """Prefetch existing Firefly transactions covering the batch date range (±1 day)."""
    list_fn = getattr(client, "list_transactions", None)
    if list_fn is None or not callable(list_fn):
        return None

    days: list[date] = []
    for row in rows:
        day, _, _ = _parse_date_and_time(_normalize_date(str(row.get("Date") or "")))
        if day is not None:
            days.append(day)
    if not days:
        return []

    start = (min(days) - timedelta(days=1)).isoformat()
    end = (max(days) + timedelta(days=1)).isoformat()
    try:
        raw_items = await list_fn(start, end)
    except FireflyError as exc:
        log.warning("No se pudo precargar historial de Firefly (%s..%s): %s", start, end, exc)
        return None

    out: list[_ExistingFireflyTx] = []
    for item in raw_items:
        group_id = str(item.get("id") or "").strip()
        for journal in item.get("attributes", {}).get("transactions", []):
            j_day, j_dt, j_has_time = _parse_date_and_time(str(journal.get("date") or ""))
            if j_day is None:
                continue
            try:
                j_cents = decimal_to_cents(abs(Decimal(str(journal.get("amount", "0")))))
            except (ValueError, TypeError, InvalidOperation):
                continue
            j_type = str(journal.get("type") or "").strip().lower()
            raw_acct = (
                journal.get("destination_id")
                if j_type == "deposit"
                else journal.get("source_id")
            )
            acct_id: int | None = None
            if raw_acct is not None and str(raw_acct).strip().isdigit():
                acct_id = int(str(raw_acct).strip())
            out.append(
                _ExistingFireflyTx(
                    group_id=group_id,
                    date_day=j_day,
                    dt=j_dt,
                    has_time=j_has_time,
                    amount_cents=j_cents,
                    tx_type=j_type,
                    account_id=acct_id,
                    description=str(journal.get("description") or "").strip(),
                    external_id=str(journal.get("external_id") or "").strip(),
                )
            )
    return out


def _match_existing_firefly_tx(
    lr: LedgerRow,
    ext_id: str,
    expected_account_id: int | None,
    existing_txs: list[_ExistingFireflyTx],
) -> tuple[_ExistingFireflyTx | None, str]:
    """Match an incoming row against unconsumed Firefly transactions (count-aware)."""
    if ext_id:
        for cand in existing_txs:
            if not cand.consumed and cand.external_id == ext_id:
                cand.consumed = True
                return cand, "external_id"

    lr_day, lr_dt, lr_has_time = _parse_date_and_time(lr.date)
    if lr_day is None:
        return None, ""

    amount_abs = abs(lr.amount_cents)
    expected_type = _expected_firefly_type(lr)

    same_day_matches: list[tuple[bool, float, _ExistingFireflyTx]] = []
    adjacent_day_matches: list[tuple[bool, float, _ExistingFireflyTx]] = []

    for cand in existing_txs:
        if cand.consumed:
            continue
        if cand.amount_cents != amount_abs:
            continue
        if cand.tx_type and cand.tx_type != expected_type:
            continue
        if (
            cand.account_id is not None
            and expected_account_id is not None
            and cand.account_id != expected_account_id
        ):
            continue

        day_diff = abs((cand.date_day - lr_day).days)
        desc_match = _descriptions_compatible(lr.description, cand.description)
        time_diff = (
            abs((lr_dt - cand.dt).total_seconds())
            if (lr_has_time and cand.has_time and lr_dt is not None and cand.dt is not None)
            else float("inf")
        )

        if day_diff == 0:
            same_day_matches.append((not desc_match, time_diff, cand))
        elif day_diff == 1 and (
            time_diff <= _CROSS_MIDNIGHT_MAX_SECONDS or desc_match
        ):
            adjacent_day_matches.append((not desc_match, time_diff, cand))

    if same_day_matches:
        same_day_matches.sort(key=lambda t: (t[0], t[1]))
        best = same_day_matches[0][2]
        best.consumed = True
        return best, "misma fecha y monto"

    if adjacent_day_matches:
        adjacent_day_matches.sort(key=lambda t: (t[0], t[1]))
        best = adjacent_day_matches[0][2]
        best.consumed = True
        return best, "fecha cercana (±12h) y mismo monto"

    return None, ""


def sanitize_csv_cell(value: str) -> str:
    """Neutralize spreadsheet formula injection characters in untrusted text fields."""
    text = (value or "").strip()
    if text and text[0] in _FORMULA_PREFIXES:
        return f"'{text}"
    return text


def _normalize_date(value: str) -> str:
    raw = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return raw


def _detect_dialect(text: str) -> type[csv.Dialect] | csv.Dialect:
    sample = text[:4096]
    first_line = sample.splitlines()[0] if sample else ""
    if ";" in first_line and first_line.count(";") >= 2:

        class _Semi(csv.Dialect):
            delimiter = ";"
            quotechar = '"'
            lineterminator = "\r\n"
            quoting = csv.QUOTE_MINIMAL

        return _Semi()
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t")
    except csv.Error:
        return csv.excel


def _resolve_classification(row: dict[str, Any], desc: str, amount_cents: int) -> MPClassification:
    cls = classify_mp_movement(
        desc,
        amount_cents,
        direccion=str(row.get("Direccion") or ""),
    )
    if cls.matched_rule:
        return cls

    json_cat = str(row.get("Categoria") or "").strip()
    json_flujo = str(row.get("Tipo_Flujo") or "").strip()
    json_label = str(row.get("Etiqueta_Normalizada") or "").strip()
    json_operativo = row.get("Es_Gasto_Operativo")
    if json_cat or json_flujo or json_label or json_operativo is not None:
        return MPClassification(
            tipo_flujo=json_flujo or cls.tipo_flujo,
            categoria=json_cat or cls.categoria,
            etiqueta_normalizada=json_label or cls.etiqueta_normalizada,
            es_gasto_operativo=(
                bool(json_operativo)
                if json_operativo is not None
                else cls.es_gasto_operativo
            ),
            matched_rule="json_metadata" if json_cat else "",
        )
    return cls


def _build_ledger_row(
    row: dict[str, Any],
    *,
    default_account: str,
    currency: str,
    source_tag: str,
) -> LedgerRow:
    operation_id = str(row.get("Operation_ID") or row.get("External_ID") or "").strip()
    desc = str(row.get("Description") or "").strip() or "Mercado Pago"
    date_str = _normalize_date(str(row.get("Date") or ""))
    if "Amount_Cents" in row and row["Amount_Cents"] is not None:
        amount_cents = int(row["Amount_Cents"])
    else:
        amount_cents = amount_to_cents(row.get("Amount", "0"))

    cls = _resolve_classification(row, desc, amount_cents)
    tx_type = map_tipo_flujo_to_tx_type(cls.tipo_flujo, amount_cents)
    cuenta_origen = str(row.get("Cuenta_Origen") or default_account or DEFAULT_MP_ACCOUNT).strip()
    row_currency = str(row.get("Currency") or currency or "ARS").strip().upper()

    saldo_cents: int | None = None
    if row.get("Saldo_Posterior") is not None:
        saldo_cents = amount_to_cents(row["Saldo_Posterior"])

    return LedgerRow(
        date=date_str,
        description=desc,
        amount_cents=amount_cents,
        category=cls.categoria,
        account=cuenta_origen,
        tx_type=tx_type,
        currency=row_currency,
        source=source_tag,
        operation_id=operation_id,
        tipo_flujo=cls.tipo_flujo,
        etiqueta_normalizada=cls.etiqueta_normalizada,
        es_gasto_operativo=cls.es_gasto_operativo,
        saldo_posterior_cents=saldo_cents,
        sync_status="pending",
    )


def load_csv_rows(csv_path: str | Path, *, max_rows: int = 5000) -> tuple[list[dict[str, Any]], str]:
    path = Path(csv_path)
    raw_bytes = path.read_bytes()
    text: str | None = None
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise ValueError("No se pudo decodificar el archivo CSV.")
    dialect = _detect_dialect(text)
    reader = csv.reader(io.StringIO(text), dialect=dialect)
    raw_rows = [[cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)]
    if not raw_rows:
        return [], "empty"

    header_idx = None
    for i, row in enumerate(raw_rows):
        cols = set(row)
        if REQUIRED_COLS.issubset(cols) or MP_STATEMENT_COLS.issubset(cols):
            header_idx = i
            break

    if header_idx is None:
        raise ValueError(
            "CSV invalido. No encontre un encabezado compatible "
            f"({sorted(REQUIRED_COLS)} o statement MP)."
        )

    headers = raw_rows[header_idx]
    data_rows = raw_rows[header_idx + 1 :]
    if len(data_rows) > max_rows:
        raise ValueError(f"El archivo excede el limite maximo de {max_rows} filas.")

    if REQUIRED_COLS.issubset(set(headers)):
        return [dict(zip(headers, row, strict=False)) for row in data_rows if len(row) >= len(headers)], "canonical"

    out: list[dict[str, Any]] = []
    for row in data_rows:
        if len(row) < len(headers):
            continue
        item = dict(zip(headers, row, strict=False))
        ref = (item.get("REFERENCE_ID") or "").strip()
        if not ref:
            continue
        cents = amount_to_cents(item.get("TRANSACTION_NET_AMOUNT", "0"))
        out.append(
            {
                "Date": _normalize_date(item.get("RELEASE_DATE", "")),
                "Description": (item.get("TRANSACTION_TYPE") or "").strip() or "Mercado Pago",
                "Amount": f"{cents_to_decimal(cents):.2f}",
                "Amount_Cents": cents,
                "External_ID": ref,
                "Operation_ID": ref,
                "Cuenta_Origen": DEFAULT_MP_ACCOUNT,
            }
        )
    return out, "mercadopago_statement"


def load_mp_json_rows(
    json_path: str | Path,
    *,
    default_account: str = DEFAULT_MP_ACCOUNT,
    default_currency: str = "ARS",
    max_rows: int = 5000,
) -> tuple[list[dict[str, Any]], str, dict[str, Any]]:
    payload = json.loads(Path(json_path).read_text(encoding="utf-8-sig"))
    if isinstance(payload, dict):
        raw_meta = payload.get("meta")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        movs = payload.get("movimientos")
        if not isinstance(movs, list):
            raise ValueError("JSON invalido: falta la lista 'movimientos'.")
    elif isinstance(payload, list):
        meta = {}
        movs = payload
    else:
        raise ValueError("JSON invalido: se esperaba un objeto con 'movimientos' o una lista.")

    if len(movs) > max_rows:
        raise ValueError(f"El archivo excede el limite maximo de {max_rows} movimientos.")

    currency = str(meta.get("moneda") or default_currency or "ARS").strip().upper()
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(movs, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Movimiento #{idx} invalido: se esperaba un objeto JSON.")
        op_id = str(item.get("operation_id") or item.get("external_id") or "").strip()
        if not op_id:
            raise ValueError(f"Movimiento #{idx} sin 'operation_id'.")
        raw_amount = item.get("monto")
        if raw_amount is None:
            raw_amount = item.get("amount", 0)
        cents = amount_to_cents(raw_amount)
        out.append(
            {
                "Date": _normalize_date(str(item.get("fecha") or item.get("date") or "")),
                "Description": str(
                    item.get("descripcion_original")
                    or item.get("description")
                    or item.get("descripcion")
                    or ""
                ).strip()
                or "Mercado Pago",
                "Amount": f"{cents_to_decimal(cents):.2f}",
                "Amount_Cents": cents,
                "External_ID": op_id,
                "Operation_ID": op_id,
                "Direccion": str(item.get("direccion") or "").strip(),
                "Tipo_Flujo": str(item.get("tipo_flujo") or "").strip(),
                "Categoria": str(item.get("categoria") or "").strip(),
                "Etiqueta_Normalizada": str(item.get("etiqueta_normalizada") or "").strip(),
                "Es_Gasto_Operativo": item.get("es_gasto_operativo"),
                "Cuenta_Origen": str(item.get("cuenta_origen") or default_account).strip()
                or default_account,
                "Currency": currency,
                "Saldo_Posterior": item.get("saldo_posterior"),
            }
        )
    return out, "mercadopago_json", meta


async def _ingest_rows_async(
    rows: list[dict[str, Any]],
    source_path: str,
    source_format: str,
    *,
    client: AsyncFireflyClient | None,
    asset_id: int,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger: Ledger | None = None,
    sync_service: SyncService | None = None,
    default_account: str = DEFAULT_MP_ACCOUNT,
    source_tag: str = "import_csv",
    dedup_by_operation_id_only: bool = True,
    dry_run: bool = False,
) -> ImportResult:
    res = ImportResult(total=len(rows))
    batch = (
        await asyncio.to_thread(ledger.create_import, source_path, source_format)
        if (ledger and not dry_run)
        else None
    )
    sync = sync_service or (
        SyncService(
            ledger=ledger,
            firefly=client,
            asset_id=asset_id,
            asset_accounts=asset_accounts,
            currency=currency,
        )
        if (client is not None and ledger is not None)
        else None
    )
    row_lock = sync.lock if sync is not None else asyncio.Lock()
    existing_ff_txs: list[_ExistingFireflyTx] | None = (
        await _load_existing_firefly_txs(client, rows)
        if (client is not None and not dry_run and not dedup_by_operation_id_only)
        else None
    )

    for i, row in enumerate(rows, 1):
        eid = str(row.get("Operation_ID") or row.get("External_ID") or "").strip()
        try:
            lr = _build_ledger_row(
                row,
                default_account=default_account,
                currency=currency,
                source_tag=source_tag,
            )
        except Exception as exc:
            res.errors += 1
            res.error_details.append(f"fila {i} (eid={eid}): {exc}")
            if ledger and batch:
                await asyncio.to_thread(
                    ledger.record_import_row, batch.id, i, row, status="error", error=str(exc)
                )
            continue

        res.by_tipo_flujo[lr.tipo_flujo] = res.by_tipo_flujo.get(lr.tipo_flujo, 0) + 1

        if dry_run:
            existing_local = (
                await asyncio.to_thread(ledger.find_by_operation_id, lr.operation_id)
                if (ledger and lr.operation_id)
                else None
            )
            if existing_local is not None and (
                client is None
                or existing_local.sync_status in {"synced", "local_only"}
                or bool(existing_local.firefly_id)
            ):
                res.skipped += 1
            else:
                res.created += 1
            continue

        row_created = False
        async with row_lock:
            existing_local = (
                await asyncio.to_thread(ledger.find_by_operation_id, lr.operation_id)
                if (ledger and lr.operation_id)
                else None
            )
            if existing_local is not None:
                already_done = (
                    client is None
                    or existing_local.sync_status in {"synced", "local_only"}
                    or bool(existing_local.firefly_id)
                )
                if already_done:
                    if existing_ff_txs is not None:
                        ext_local = f"mp-{lr.operation_id}" if lr.operation_id else ""
                        for cand in existing_ff_txs:
                            if cand.consumed:
                                continue
                            if (existing_local.firefly_id and cand.group_id == existing_local.firefly_id) or (
                                ext_local and cand.external_id == ext_local
                            ):
                                cand.consumed = True
                                break
                    res.skipped += 1
                    if ledger and batch:
                        await asyncio.to_thread(
                            ledger.record_import_row, batch.id, i, row, status="skipped"
                        )
                    continue

            # Local-first write: persist pending row before calling Firefly so no orphan tx exists
            if ledger is not None:
                if existing_local is not None:
                    row_idx = existing_local._row_index
                    lr._row_index = row_idx
                else:
                    row_idx, was_inserted = await asyncio.to_thread(ledger.append, lr)
                    if not was_inserted:
                        res.skipped += 1
                        if batch:
                            await asyncio.to_thread(
                                ledger.record_import_row, batch.id, i, row, status="skipped"
                            )
                        continue
                    lr._row_index = row_idx

            if client is not None and sync is not None:
                ext_id = f"mp-{lr.operation_id}" if lr.operation_id else lr.idempotency_key
                try:
                    matched_tx: _ExistingFireflyTx | None = None
                    match_reason = ""
                    if existing_ff_txs is not None:
                        expected_acct_id = resolve_asset_account_id(
                            lr.account,
                            sync.asset_accounts,
                            default_asset_id=sync.asset_id,
                        )
                        matched_tx, match_reason = _match_existing_firefly_tx(
                            lr,
                            ext_id,
                            expected_acct_id,
                            existing_ff_txs,
                        )

                    if matched_tx is not None:
                        if ledger is not None:
                            await asyncio.to_thread(
                                ledger.update_row,
                                lr._row_index,
                                firefly_id=matched_tx.group_id,
                                sync_status="synced",
                            )
                        res.skipped += 1
                        if match_reason != "external_id":
                            res.skipped_details.append(
                                f"{lr.date[:10]} {lr.amount_display} '{lr.description}' "
                                f"≈ #{matched_tx.group_id} '{matched_tx.description}' ({match_reason})"
                            )
                        if ledger and batch:
                            await asyncio.to_thread(
                                ledger.record_import_row, batch.id, i, row, status="skipped"
                            )
                        continue

                    existing_fid = (
                        await client.find_transaction_id_by_external_id(ext_id) if ext_id else None
                    )
                    if existing_fid:
                        if ledger is not None:
                            await asyncio.to_thread(
                                ledger.update_row,
                                lr._row_index,
                                firefly_id=existing_fid,
                                sync_status="synced",
                            )
                        res.skipped += 1
                        if ledger and batch:
                            await asyncio.to_thread(
                                ledger.record_import_row, batch.id, i, row, status="skipped"
                            )
                        continue

                    find_dup_fn = getattr(client, "find_duplicate", None)
                    if (
                        existing_ff_txs is None
                        and not dedup_by_operation_id_only
                        and callable(find_dup_fn)
                        and await find_dup_fn(lr.date, lr.amount_cents, lr.description)
                    ):
                        res.skipped += 1
                        if ledger and batch:
                            await asyncio.to_thread(
                                ledger.record_import_row, batch.id, i, row, status="skipped"
                            )
                        continue

                    fid = await sync.push_to_firefly(lr)
                    if fid == "local_only":
                        res.local_only += 1
                        if ledger is not None:
                            await asyncio.to_thread(
                                ledger.update_row,
                                lr._row_index,
                                firefly_id="",
                                sync_status="local_only",
                            )
                    else:
                        if ledger is not None:
                            await asyncio.to_thread(
                                ledger.update_row,
                                lr._row_index,
                                firefly_id=fid,
                                sync_status="synced",
                            )
                except FireflyError as exc:
                    res.errors += 1
                    res.error_details.append(f"fila {i} (eid={eid}): {exc}")
                    if ledger is not None:
                        next_status = "failed" if exc.is_retryable else "permanent_error"
                        await asyncio.to_thread(
                            ledger.update_row, lr._row_index, sync_status=next_status
                        )
                    if ledger and batch:
                        await asyncio.to_thread(
                            ledger.record_import_row,
                            batch.id,
                            i,
                            row,
                            status="error",
                            error=str(exc),
                        )
                    continue

            res.created += 1
            row_created = True
            if ledger and batch:
                await asyncio.to_thread(
                    ledger.record_import_row, batch.id, i, row, status="created"
                )
        if row_created and client is not None:
            await asyncio.sleep(0.03)

    if ledger and batch:
        await asyncio.to_thread(
            ledger.finish_import,
            batch.id,
            total=res.total,
            created=res.created,
            skipped=res.skipped,
            errors=res.errors,
        )
    return res


async def import_csv_file_async(
    csv_path: str | Path,
    *,
    client: AsyncFireflyClient | None,
    asset_id: int = 1,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger: Ledger | None = None,
    sync_service: SyncService | None = None,
    dry_run: bool = False,
    max_rows: int = 5000,
) -> ImportResult:
    rows, source_format = await asyncio.to_thread(load_csv_rows, csv_path, max_rows=max_rows)
    return await _ingest_rows_async(
        rows,
        str(csv_path),
        source_format,
        client=client,
        asset_id=asset_id,
        asset_accounts=asset_accounts,
        currency=currency,
        ledger=ledger,
        sync_service=sync_service,
        default_account=DEFAULT_MP_ACCOUNT,
        source_tag="import_csv",
        dedup_by_operation_id_only=False,
        dry_run=dry_run,
    )


async def import_mp_json_file_async(
    json_path: str | Path,
    *,
    client: AsyncFireflyClient | None = None,
    asset_id: int = 1,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger: Ledger | None = None,
    sync_service: SyncService | None = None,
    default_account: str = DEFAULT_MP_ACCOUNT,
    dry_run: bool = False,
    max_rows: int = 5000,
) -> ImportResult:
    rows, source_format, _ = await asyncio.to_thread(
        load_mp_json_rows,
        json_path,
        default_account=default_account,
        default_currency=currency,
        max_rows=max_rows,
    )
    return await _ingest_rows_async(
        rows,
        str(json_path),
        source_format,
        client=client,
        asset_id=asset_id,
        asset_accounts=asset_accounts,
        currency=currency,
        ledger=ledger,
        sync_service=sync_service,
        default_account=default_account,
        source_tag="import_mp_json",
        dedup_by_operation_id_only=False,
        dry_run=dry_run,
    )
