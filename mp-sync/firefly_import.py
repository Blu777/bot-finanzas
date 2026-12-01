"""Importa transacciones de resumenes de Mercado Pago (CSV o JSON) a Firefly III y Ledger."""
from __future__ import annotations

import csv
import io
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path

from firefly_client import FireflyClient
from money_utils import cents_to_decimal, parse_amount_to_cents
from mp_classifier import MPClassification, classify_mp_movement, map_tipo_flujo_to_tx_type
from nl_expense import LedgerRow, _push_firefly


log = logging.getLogger(__name__)

REQUIRED_COLS = {"Date", "Description", "Amount", "External_ID"}
MP_STATEMENT_COLS = {
    "RELEASE_DATE",
    "TRANSACTION_TYPE",
    "REFERENCE_ID",
    "TRANSACTION_NET_AMOUNT",
}
DEFAULT_MP_ACCOUNT = "Mercado Pago ARS"


@dataclass
class ImportResult:
    total: int = 0
    created: int = 0
    skipped: int = 0
    errors: int = 0
    local_only: int = 0
    error_details: list[str] = field(default_factory=list)
    by_tipo_flujo: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        lines = [
            f"Total filas: {self.total}",
            f"Creadas:     {self.created}",
            f"Ya existian: {self.skipped}",
            f"Errores:     {self.errors}",
        ]
        if self.local_only:
            lines.append(f"Solo local:  {self.local_only}")
        if self.by_tipo_flujo:
            lines.append("")
            lines.append("Por tipo_flujo:")
            for k in sorted(self.by_tipo_flujo):
                lines.append(f"  - {k}: {self.by_tipo_flujo[k]}")
        if self.error_details:
            lines.append("")
            lines.append("Errores:")
            lines.extend(f"- {e}" for e in self.error_details[:5])
            if len(self.error_details) > 5:
                lines.append(f"... y {len(self.error_details) - 5} mas")
        return "\n".join(lines)


def _amount_to_cents(value: str | int | float) -> int:
    """Convierte un monto a centavos enteros usando Decimal para exactitud."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value * 100
    if isinstance(value, float):
        return int((Decimal(str(value)) * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))
    raw = (str(value) if value is not None else "").strip()
    if not raw:
        return 0
    try:
        return int((Decimal(raw) * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))
    except InvalidOperation:
        pass
    cents = parse_amount_to_cents(raw)
    if cents is not None:
        return cents
    if "," in raw:
        raw = raw.replace(".", "").replace(",", ".")
    return int((Decimal(raw) * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def _parse_amount(value: str) -> int:
    """Parse amount to integer cents for precise handling."""
    return _amount_to_cents(value)


def _normalize_date(value: str) -> str:
    raw = (value or "").strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return raw


def _detect_dialect(text: str) -> csv.Dialect:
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


def _resolve_classification(row: dict, desc: str, amount_cents: int) -> MPClassification:
    """Aplica reglas deterministicas primero y usa metadata pre-clasificada si no hay match."""
    cls = classify_mp_movement(
        desc,
        amount_cents,
        direccion=str(row.get("Direccion") or ""),
    )
    if cls.matched_rule:
        return cls

    json_cat = (row.get("Categoria") or "").strip()
    json_flujo = (row.get("Tipo_Flujo") or "").strip()
    json_label = (row.get("Etiqueta_Normalizada") or "").strip()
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
    row: dict,
    *,
    default_account: str,
    currency: str,
    source_tag: str,
) -> LedgerRow:
    operation_id = str(row.get("Operation_ID") or row.get("External_ID") or "").strip()
    desc = (row.get("Description") or "").strip() or "Mercado Pago"
    date_str = _normalize_date(str(row.get("Date") or ""))
    if "Amount_Cents" in row and row["Amount_Cents"] is not None:
        amount_cents = int(row["Amount_Cents"])
    else:
        amount_cents = _amount_to_cents(row.get("Amount", "0"))

    cls = _resolve_classification(row, desc, amount_cents)
    tx_type = map_tipo_flujo_to_tx_type(cls.tipo_flujo, amount_cents)
    cuenta_origen = str(row.get("Cuenta_Origen") or default_account or DEFAULT_MP_ACCOUNT).strip()
    row_currency = str(row.get("Currency") or currency or "ARS").strip().upper()

    saldo_cents: int | None = None
    if row.get("Saldo_Posterior") is not None:
        saldo_cents = _amount_to_cents(row["Saldo_Posterior"])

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


def _post_tx(
    client: FireflyClient,
    asset_id: int,
    currency: str,
    row: dict,
    *,
    asset_accounts: dict[str, int] | None = None,
    ledger_row: LedgerRow | None = None,
    dedup_by_operation_id_only: bool = False,
) -> tuple[str, str]:
    """Envia un movimiento a Firefly III evitando duplicados por operation_id.

    Retorna (status, firefly_id): status in {'ok', 'skip', 'local_only'}.
    """
    lr = ledger_row or _build_ledger_row(
        row,
        default_account=DEFAULT_MP_ACCOUNT,
        currency=currency,
        source_tag="import-csv",
    )
    op_id = lr.operation_id or str(row.get("External_ID") or "").strip()
    eid = f"mp-{op_id}" if op_id else lr.idempotency_key
    if eid and client.transaction_exists(eid):
        return ("skip", "")

    if not dedup_by_operation_id_only and not op_id:
        if client.find_duplicate(lr.date, lr.amount_cents, lr.description):
            amount_str = f"{cents_to_decimal(abs(lr.amount_cents)):.2f}"
            log.info(
                "Duplicado detectado por fecha/monto/desc: %s %s %s",
                lr.date,
                amount_str,
                lr.description,
            )
            return ("skip", "")

    fid = _push_firefly(
        lr,
        firefly=client,
        asset_id=asset_id,
        currency=lr.currency or currency,
        asset_accounts=asset_accounts,
    )
    if fid == "local_only":
        return ("local_only", "")
    return ("ok", fid)


def _load_rows(csv_path: str) -> tuple[list[dict], str]:
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        text = f.read()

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
        first = raw_rows[0] if raw_rows else []
        raise ValueError(
            "CSV invalido. No encontre un encabezado compatible. "
            f"Esperaba {sorted(REQUIRED_COLS)} o statement MP con {sorted(MP_STATEMENT_COLS)}. "
            f"Primera fila: {first}"
        )

    headers = raw_rows[header_idx]
    data_rows = raw_rows[header_idx + 1 :]

    if REQUIRED_COLS.issubset(set(headers)):
        return [dict(zip(headers, row)) for row in data_rows if len(row) >= len(headers)], "canonical"

    if MP_STATEMENT_COLS.issubset(set(headers)):
        out: list[dict] = []
        for row in data_rows:
            if len(row) < len(headers):
                continue
            item = dict(zip(headers, row))
            ref = (item.get("REFERENCE_ID") or "").strip()
            if not ref:
                continue
            cents = _parse_amount(item.get("TRANSACTION_NET_AMOUNT", "0"))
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

    raise ValueError(f"CSV invalido. Encabezado no compatible: {headers}")


def _load_mp_json_rows(
    json_path: str | Path,
    *,
    default_account: str = DEFAULT_MP_ACCOUNT,
    default_currency: str = "ARS",
) -> tuple[list[dict], str, dict]:
    """Carga movimientos desde un resumen JSON de Mercado Pago."""
    with open(json_path, encoding="utf-8-sig") as f:
        payload = json.load(f)

    if isinstance(payload, dict):
        meta = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
        movs = payload.get("movimientos")
        if movs is None:
            raise ValueError("JSON invalido: falta la clave 'movimientos'.")
    elif isinstance(payload, list):
        meta = {}
        movs = payload
    else:
        raise ValueError("JSON invalido: se esperaba un objeto con 'movimientos' o una lista.")

    currency = str(meta.get("moneda") or default_currency or "ARS").strip().upper()
    out: list[dict] = []
    for idx, item in enumerate(movs, 1):
        if not isinstance(item, dict):
            raise ValueError(f"Movimiento #{idx} invalido: se esperaba un objeto JSON.")
        op_id = str(item.get("operation_id") or item.get("external_id") or "").strip()
        if not op_id:
            raise ValueError(f"Movimiento #{idx} sin 'operation_id'.")
        raw_amount = item.get("monto")
        if raw_amount is None:
            raw_amount = item.get("amount", 0)
        cents = _amount_to_cents(raw_amount)
        out.append(
            {
                "Date": _normalize_date(str(item.get("fecha") or item.get("date") or "")),
                "Description": str(
                    item.get("descripcion_original") or item.get("description") or ""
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


def _ingest_rows(
    rows: list[dict],
    source_path: str,
    source_format: str,
    *,
    client: FireflyClient | None,
    asset_id: int,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger=None,
    default_account: str = DEFAULT_MP_ACCOUNT,
    source_tag: str = "import_csv",
    dedup_by_operation_id_only: bool = True,
    dry_run: bool = False,
) -> ImportResult:
    res = ImportResult()
    res.total = len(rows)
    batch = ledger.create_import(source_path, source_format) if (ledger and not dry_run) else None

    log.info("Procesando %d filas (%s, asset_id=%d)", res.total, source_format, asset_id)

    for i, row in enumerate(rows, 1):
        eid = str(row.get("Operation_ID") or row.get("External_ID") or "").strip()
        try:
            lr = _build_ledger_row(
                row,
                default_account=default_account,
                currency=currency,
                source_tag=source_tag,
            )
        except Exception as e:
            res.errors += 1
            res.error_details.append(f"fila {i} (eid={eid}): {e}")
            if ledger and batch:
                ledger.record_import_row(batch.id, i, row, status="error", error=str(e))
            log.warning("Error parseando fila %d eid=%s: %s", i, eid, e)
            continue

        res.by_tipo_flujo[lr.tipo_flujo] = res.by_tipo_flujo.get(lr.tipo_flujo, 0) + 1

        # 1. Deduplicacion en Ledger local por operation_id
        existing_local = (
            ledger.find_by_operation_id(lr.operation_id)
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
                res.skipped += 1
                if ledger and batch:
                    ledger.record_import_row(batch.id, i, row, status="skipped")
                continue

        if dry_run:
            res.created += 1
            continue

        try:
            if client is not None:
                status, fid = _post_tx(
                    client,
                    asset_id,
                    currency,
                    row,
                    asset_accounts=asset_accounts,
                    ledger_row=lr,
                    dedup_by_operation_id_only=dedup_by_operation_id_only,
                )
            else:
                status, fid = ("pending_local", "")
        except Exception as e:
            res.errors += 1
            res.error_details.append(f"fila {i} (eid={eid}): {e}")
            if ledger and batch:
                ledger.record_import_row(batch.id, i, row, status="error", error=str(e))
            log.warning("Error fila %d eid=%s: %s", i, eid, e)
            continue

        if status == "skip":
            res.skipped += 1
            if ledger and batch:
                ledger.record_import_row(batch.id, i, row, status="skipped")
            continue

        if status == "local_only":
            lr.sync_status = "local_only"
            lr.firefly_id = ""
            res.local_only += 1
        elif status == "ok":
            lr.sync_status = "synced"
            lr.firefly_id = fid
        else:
            lr.sync_status = "pending"

        if ledger:
            if existing_local is not None:
                ledger.update_row(
                    existing_local._row_index,
                    firefly_id=lr.firefly_id,
                    sync_status=lr.sync_status,
                )
            else:
                _, was_inserted = ledger.append(lr)
                if not was_inserted:
                    res.skipped += 1
                    if batch:
                        ledger.record_import_row(batch.id, i, row, status="skipped")
                    continue

        res.created += 1
        if ledger and batch:
            ledger.record_import_row(batch.id, i, row, status="created")
        if client is not None:
            time.sleep(0.05)

    if ledger and batch:
        ledger.finish_import(
            batch.id,
            total=res.total,
            created=res.created,
            skipped=res.skipped,
            errors=res.errors,
        )
    return res


def import_csv_file(
    csv_path: str,
    *,
    client: FireflyClient | None,
    asset_id: int = 1,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger=None,
    dry_run: bool = False,
) -> ImportResult:
    rows, source_format = _load_rows(csv_path)
    return _ingest_rows(
        rows,
        csv_path,
        source_format,
        client=client,
        asset_id=asset_id,
        asset_accounts=asset_accounts,
        currency=currency,
        ledger=ledger,
        default_account=DEFAULT_MP_ACCOUNT,
        source_tag="import_csv",
        dedup_by_operation_id_only=True,
        dry_run=dry_run,
    )


def import_mp_json_file(
    json_path: str | Path,
    *,
    client: FireflyClient | None = None,
    asset_id: int = 1,
    asset_accounts: dict[str, int] | None = None,
    currency: str = "ARS",
    ledger=None,
    default_account: str = DEFAULT_MP_ACCOUNT,
    dry_run: bool = False,
) -> ImportResult:
    """Importa un resumen JSON de Mercado Pago (deduplicando por operation_id)."""
    rows, source_format, _ = _load_mp_json_rows(
        json_path,
        default_account=default_account,
        default_currency=currency,
    )
    return _ingest_rows(
        rows,
        str(json_path),
        source_format,
        client=client,
        asset_id=asset_id,
        asset_accounts=asset_accounts,
        currency=currency,
        ledger=ledger,
        default_account=default_account,
        source_tag="import_mp_json",
        dedup_by_operation_id_only=True,
        dry_run=dry_run,
    )
