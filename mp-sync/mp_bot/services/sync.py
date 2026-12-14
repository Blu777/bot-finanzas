"""Idempotent Firefly III <-> SQLite synchronization service with concurrency locking."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError
from mp_bot.core.config import resolve_asset_account_id
from mp_bot.domain.models import LedgerRow, ParsedExpense, RecordResult
from mp_bot.domain.money import cents_to_api_amount, generate_idempotency_key
from mp_bot.storage.ledger import Ledger

log = logging.getLogger(__name__)


def _firefly_transaction_date(row_date: str) -> str:
    raw = (row_date or "").strip()
    if len(raw) > 10:
        try:
            dt = datetime.fromisoformat(raw)
            if dt.tzinfo is None:
                dt = dt.astimezone()
            return dt.isoformat(timespec="seconds")
        except ValueError:
            pass
    try:
        parsed = datetime.strptime(raw[:10], "%Y-%m-%d").date()
    except ValueError:
        return row_date
    now = datetime.now().astimezone()
    if parsed == now.date():
        return now.isoformat(timespec="seconds")
    return datetime.combine(parsed, datetime.min.time()).astimezone().isoformat(timespec="seconds")


def _resolve_counterpart_asset_id(
    row: LedgerRow,
    account_id: int,
    asset_accounts: dict[str, int] | None,
) -> int:
    if row.account_dest:
        return resolve_asset_account_id(
            row.account_dest,
            asset_accounts,
            default_asset_id=account_id,
        )
    if not asset_accounts:
        return account_id
    candidates: tuple[str, ...] = ()
    if row.tipo_flujo == "movimiento_reserva":
        candidates = ("reserva", "reservas", "reserva pc", "mp reserva")
    elif row.tipo_flujo == "transferencia_propia":
        candidates = ("banco", "cuenta propia")
    for alias in candidates:
        resolved = resolve_asset_account_id(
            alias,
            asset_accounts,
            default_asset_id=account_id,
        )
        if resolved != account_id:
            return resolved
    return account_id


def _external_id_for_row(row: LedgerRow) -> str:
    op_id = (row.operation_id or "").strip()
    if op_id:
        return f"mp-{op_id}"
    return row.idempotency_key or generate_idempotency_key(
        row.date, row.amount_cents, row.description, currency=row.currency
    )


class SyncService:
    """Coordinates atomic local ledger writes with idempotent Firefly III sync."""

    def __init__(
        self,
        *,
        ledger: Ledger,
        firefly: AsyncFireflyClient,
        asset_id: int,
        asset_accounts: dict[str, int] | None = None,
        currency: str = "ARS",
    ):
        self.ledger = ledger
        self.firefly = firefly
        self.asset_id = asset_id
        self.asset_accounts = asset_accounts or {"default": asset_id}
        self.currency = currency
        self._sync_lock = asyncio.Lock()
        self._retry_lock = self._sync_lock

    @property
    def lock(self) -> asyncio.Lock:
        return self._sync_lock

    async def push_to_firefly(self, row: LedgerRow) -> str:
        """Push a LedgerRow to Firefly III. Returns Firefly group ID or 'local_only'."""
        is_withdrawal = row.amount_cents < 0
        account_id = resolve_asset_account_id(
            row.account,
            self.asset_accounts,
            default_asset_id=self.asset_id,
        )
        amount_abs = cents_to_api_amount(row.amount_cents)
        desc = row.description or ("Gasto" if is_withdrawal else "Ingreso")
        tx_date = _firefly_transaction_date(row.date)
        ext_id = _external_id_for_row(row)
        tx_currency = (row.currency or self.currency or "ARS").upper()

        if row.source.startswith("import"):
            tags = ["mercadopago", row.source]
            if row.tipo_flujo:
                tags.append(f"flujo:{row.tipo_flujo}")
            if not row.es_gasto_operativo:
                tags.append("no-operativo")
            notes_parts = [f"Importado ({row.source})."]
            if row.etiqueta_normalizada:
                notes_parts.append(f"Etiqueta: {row.etiqueta_normalizada}.")
            if row.operation_id:
                notes_parts.append(f"operation_id: {row.operation_id}.")
            if row.account:
                notes_parts.append(f"Cuenta: {row.account}.")
            notes = " ".join(notes_parts)
        else:
            tags = ["telegram-bot", "nl"]
            notes = "Registrado via Telegram bot."

        tx: dict[str, Any]
        if row.tx_type == "transferencia":
            dest_id = _resolve_counterpart_asset_id(row, account_id, self.asset_accounts)
            if dest_id == account_id:
                return "local_only"
            if row.tipo_flujo in {"movimiento_reserva", "transferencia_propia"} and row.amount_cents > 0:
                src_id, dst_id = dest_id, account_id
            else:
                src_id, dst_id = account_id, dest_id
            tx = {
                "type": "transfer",
                "date": tx_date,
                "amount": amount_abs,
                "currency_code": tx_currency,
                "description": desc,
                "source_id": src_id,
                "destination_id": dst_id,
                "tags": tags,
                "notes": notes,
                "external_id": ext_id,
            }
        else:
            tx = {
                "type": "withdrawal" if is_withdrawal else "deposit",
                "date": tx_date,
                "amount": amount_abs,
                "currency_code": tx_currency,
                "description": desc,
                "tags": tags,
                "notes": notes,
                "external_id": ext_id,
            }
            if is_withdrawal:
                tx["source_id"] = account_id
                tx["destination_name"] = desc
            else:
                tx["source_name"] = desc
                tx["destination_id"] = account_id

        if row.category:
            tx["category_name"] = row.category

        payload = {
            "error_if_duplicate_hash": False,
            "apply_rules": not bool(row.category),
            "fire_webhooks": False,
            "transactions": [tx],
        }
        resp = await self.firefly.create_transaction(payload)
        data = resp.get("data") if isinstance(resp, dict) else None
        fid = str(data.get("id") or "").strip() if isinstance(data, dict) else ""
        if not fid:
            raise FireflyError("Firefly respondio OK pero sin ID de transaccion.")
        return fid

    async def record_expense(self, parsed: ParsedExpense) -> RecordResult:
        if parsed.amount_cents == 0:
            return RecordResult(
                action="noop",
                row=LedgerRow(
                    date=parsed.date,
                    description=parsed.description,
                    amount_cents=0,
                    category=parsed.category,
                    account=parsed.account,
                    currency=parsed.currency,
                    tx_type=parsed.tx_type,
                ),
                message="No se reconocio un monto.",
            )

        async with self._sync_lock:
            return await self._record_expense_locked(parsed)

    async def _record_expense_locked(self, parsed: ParsedExpense) -> RecordResult:
        match = await asyncio.to_thread(
            self.ledger.find_match,
            parsed.amount_cents,
            parsed.date,
            tolerance_days=0,
            description=parsed.description,
            currency=parsed.currency,
        )

        if match is not None:
            if not match.category and parsed.category:
                await asyncio.to_thread(
                    self.ledger.update_row, match._row_index, category=parsed.category
                )
                match.category = parsed.category
                if match.firefly_id:
                    try:
                        await self.firefly.update_transaction_category(
                            match.firefly_id, parsed.category
                        )
                    except FireflyError as exc:
                        log.error("Actualizar categoria en Firefly fallo (#%d): %s", match._row_index, exc)

            if match.firefly_id or match.sync_status == "local_only":
                return RecordResult(
                    action="already_synced",
                    row=match,
                    message="Ya existia en el ledger y en Firefly.",
                )

            updates: dict[str, Any] = {}
            for attr, val in (
                ("date", parsed.date),
                ("account", parsed.account),
                ("account_dest", parsed.account_dest),
                ("tx_type", parsed.tx_type),
                ("currency", parsed.currency),
            ):
                if val and getattr(match, attr) != val:
                    updates[attr] = val
                    setattr(match, attr, val)
            if updates:
                await asyncio.to_thread(self.ledger.update_row, match._row_index, **updates)

            return await self._sync_existing_row(match, success_action="synced_from_csv")

        new_row = LedgerRow(
            date=parsed.date,
            description=parsed.description,
            amount_cents=parsed.amount_cents,
            category=parsed.category,
            account=parsed.account,
            account_dest=parsed.account_dest,
            currency=parsed.currency,
            tx_type=parsed.tx_type,
            source="bot",
            sync_status="pending",
            installment_group=parsed.installment_group,
            installment_current=parsed.installment_current,
            installment_total=parsed.installment_total,
        )
        idx, was_inserted = await asyncio.to_thread(self.ledger.append, new_row)
        if not was_inserted:
            existing = await asyncio.to_thread(self.ledger.get_by_id, idx)
            if existing is not None:
                if existing.firefly_id or existing.sync_status == "local_only":
                    return RecordResult(
                        action="already_synced",
                        row=existing,
                        message="Transaccion ya existia (detectado por fingerprint).",
                    )
                return await self._sync_existing_row(existing, success_action="synced_duplicate")

        new_row._row_index = idx
        return await self._sync_existing_row(new_row, success_action="created")

    async def _sync_existing_row(self, row: LedgerRow, *, success_action: str) -> RecordResult:
        ext_id = _external_id_for_row(row)
        try:
            existing_fid = await self.firefly.find_transaction_id_by_external_id(ext_id)
            if existing_fid:
                row.firefly_id = existing_fid
                row.sync_status = "synced"
                await asyncio.to_thread(
                    self.ledger.update_row,
                    row._row_index,
                    firefly_id=existing_fid,
                    sync_status="synced",
                )
                return RecordResult(
                    action="already_synced",
                    row=row,
                    message="Recuperada transaccion ya existente en Firefly.",
                )

            fid = await self.push_to_firefly(row)
            if fid == "local_only":
                row.firefly_id = ""
                row.sync_status = "local_only"
                await asyncio.to_thread(
                    self.ledger.update_row,
                    row._row_index,
                    firefly_id="",
                    sync_status="local_only",
                )
                return RecordResult(
                    action=success_action,
                    row=row,
                    message="Guardado en ledger local (transferencia sin cuenta contraparte en Firefly).",
                )

            row.firefly_id = fid
            row.sync_status = "synced"
            await asyncio.to_thread(
                self.ledger.update_row,
                row._row_index,
                firefly_id=fid,
                sync_status="synced",
            )
            return RecordResult(
                action=success_action,
                row=row,
                message="Agregado al ledger y a Firefly.",
            )
        except FireflyError as exc:
            next_status = "failed" if exc.is_retryable else "permanent_error"
            row.sync_status = next_status
            await asyncio.to_thread(
                self.ledger.update_row, row._row_index, sync_status=next_status
            )
            log.error("Push a Firefly fallo (entry #%d, status=%s): %s", row._row_index, next_status, exc)
            if not exc.is_retryable:
                return RecordResult(
                    action="created_pending" if success_action == "created" else "sync_failed",
                    row=row,
                    message=(
                        f"Guardado localmente, pero Firefly rechazo la transaccion "
                        f"(HTTP {exc.status_code}); requiere revision manual."
                    ),
                )
            return RecordResult(
                action="created_pending" if success_action == "created" else "sync_failed",
                row=row,
                message="Guardado localmente. Firefly no respondio; se reintentara automaticamente.",
            )

    async def retry_sync(self, *, limit: int = 50) -> tuple[int, int]:
        """Serialize retry_sync with asyncio.Lock and ALWAYS check external_id before POST."""
        async with self._sync_lock:
            to_retry = await asyncio.to_thread(self.ledger.get_unsynced, limit)
            ok = 0
            failed = 0
            for row in to_retry:
                ext_id = _external_id_for_row(row)
                try:
                    existing_fid = await self.firefly.find_transaction_id_by_external_id(ext_id)
                    if existing_fid:
                        await asyncio.to_thread(
                            self.ledger.update_row,
                            row._row_index,
                            firefly_id=existing_fid,
                            sync_status="synced",
                        )
                        log.info(
                            "retry_sync recupero tx existente en Firefly: entry #%d -> ff#%s",
                            row._row_index,
                            existing_fid,
                        )
                        ok += 1
                        continue

                    fid = await self.push_to_firefly(row)
                    if fid == "local_only":
                        await asyncio.to_thread(
                            self.ledger.update_row, row._row_index, sync_status="local_only"
                        )
                    else:
                        await asyncio.to_thread(
                            self.ledger.update_row,
                            row._row_index,
                            firefly_id=fid,
                            sync_status="synced",
                        )
                    ok += 1
                except FireflyError as exc:
                    next_status = "failed" if exc.is_retryable else "permanent_error"
                    await asyncio.to_thread(
                        self.ledger.update_row, row._row_index, sync_status=next_status
                    )
                    log.error(
                        "retry_sync fallo para entry #%d (status=%s): %s",
                        row._row_index,
                        next_status,
                        exc,
                    )
                    failed += 1
            return ok, failed

    async def undo_entry(self, row_id: int) -> tuple[LedgerRow | None, str]:
        """Firefly-first undo: delete in Firefly BEFORE deleting in SQLite."""
        async with self._sync_lock:
            return await self._undo_entry_locked(row_id)

    async def _undo_entry_locked(self, row_id: int) -> tuple[LedgerRow | None, str]:
        entry = await asyncio.to_thread(self.ledger.get_by_id, row_id)
        if entry is None:
            return None, "No encontre esa entrada en el ledger."

        firefly_note = "No estaba sincronizado con Firefly."
        if entry.firefly_id:
            if not entry.firefly_id.isdigit():
                firefly_note = f"ID de Firefly invalido ({entry.firefly_id}); solo borrado local."
            else:
                try:
                    await self.firefly.delete_transaction(int(entry.firefly_id))
                    firefly_note = f"Borrado de Firefly: tx #{entry.firefly_id}"
                except FireflyError as exc:
                    if exc.status_code == 404:
                        firefly_note = f"La tx #{entry.firefly_id} ya no existia en Firefly."
                    else:
                        return None, (
                            f"No se pudo borrar tx #{entry.firefly_id} en Firefly; "
                            "no se borro del ledger local para evitar inconsistencia."
                        )

        try:
            removed = await asyncio.to_thread(self.ledger.delete_by_id, row_id)
        except Exception as exc:
            log.exception("Fallo borrado local en undo_entry (#%d): %s", row_id, exc)
            if entry.firefly_id:
                return None, (
                    f"{firefly_note}, pero fallo el borrado en el ledger local (#{row_id}). "
                    "Revisa la entrada manualmente."
                )
            return None, f"Error borrando la entrada #{row_id} del ledger local."
        if removed is None:
            return None, "La entrada ya habia sido eliminada."
        return removed, firefly_note

    async def undo_installment_group(self, group_id: str) -> tuple[list[LedgerRow], list[str]]:
        """Delete all installments in a group (Firefly-first per installment)."""
        async with self._sync_lock:
            entries = await asyncio.to_thread(self.ledger.find_by_installment_group, group_id)
            if not entries:
                return [], ["No encontre cuotas para ese grupo."]
            deleted: list[LedgerRow] = []
            notes: list[str] = []
            for entry in entries:
                removed, note = await self._undo_entry_locked(entry._row_index)
                if removed is not None:
                    deleted.append(removed)
                else:
                    notes.append(f"#{entry._row_index}: {note}")
            return deleted, notes
