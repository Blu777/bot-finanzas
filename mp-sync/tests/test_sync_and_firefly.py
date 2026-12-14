"""Tests for AsyncFireflyClient, SyncService concurrency/idempotency, and Firefly-first undo."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError
from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.services.sync import SyncService, _firefly_transaction_date
from mp_bot.storage.ledger import Ledger


@pytest.mark.asyncio
async def test_firefly_client_retries_get_not_post_and_find_duplicate() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/v1/categories":
            if sum(1 for m, p in calls if m == "GET" and p == "/api/v1/categories") == 1:
                return httpx.Response(503, text="Service Unavailable")
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"name": "Comida"}}]})
        if request.method == "POST" and request.url.path == "/api/v1/transactions":
            return httpx.Response(500, text="Internal Error")
        if request.method == "GET" and request.url.path == "/api/v1/transactions":
            # 1 candidate with same amount ($50.00) but completely different description
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "10",
                            "attributes": {
                                "transactions": [
                                    {"amount": "50.00", "description": "Cafe Starbucks", "external_id": ""}
                                ]
                            },
                        }
                    ]
                },
            )
        return httpx.Response(404)

    client = AsyncFireflyClient(
        "http://firefly.test",
        "secret-token",
        retries=2,
        transport=httpx.MockTransport(handler),
    )
    try:
        cats = await client.list_categories()
        assert len(cats) == 1
        assert sum(1 for m, p in calls if m == "GET" and p == "/api/v1/categories") == 2

        with pytest.raises(FireflyError):
            await client.create_transaction({"transactions": []})
        # POST must NEVER be retried automatically
        assert sum(1 for m, p in calls if m == "POST" and p == "/api/v1/transactions") == 1

        # P0 regression: single candidate with unrelated description must NOT be flagged duplicate
        assert await client.find_duplicate("2026-11-20", -5000, "Recarga SUBE") is False
        assert await client.find_duplicate("2026-11-20", -5000, "Starbucks Cafe") is True
    finally:
        await client.aclose()


class _FakeFirefly:
    def __init__(self, *, fail_create: bool = False, fail_delete: bool = False):
        self.fail_create = fail_create
        self.fail_delete = fail_delete
        self.by_ext: dict[str, str] = {}
        self.created_count = 0
        self.deleted_ids: list[int] = []

    async def find_transaction_id_by_external_id(self, external_id: str) -> str | None:
        return self.by_ext.get(external_id)

    async def create_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
        await asyncio.sleep(0.02)  # Encourage race condition if lock is missing
        if self.fail_create:
            raise FireflyError("timeout", status_code=504)
        self.created_count += 1
        tx = payload["transactions"][0]
        fid = str(100 + self.created_count)
        self.by_ext[tx["external_id"]] = fid
        return {"data": {"id": fid}}

    async def delete_transaction(self, group_id: int) -> None:
        if self.fail_delete:
            raise FireflyError("server down", status_code=500)
        self.deleted_ids.append(group_id)

    async def update_transaction_category(self, group_id: str, category_name: str) -> dict[str, Any]:
        return {}


@pytest.mark.asyncio
async def test_sync_service_concurrent_retry_and_firefly_id_recovery(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "sync.sqlite")
    ff = _FakeFirefly()
    sync = SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts={"MP": 1, "Banco": 2})  # type: ignore[arg-type]

    # Row 1: already exists in Firefly (timeout happened after Firefly created it), status='pending'
    r1 = LedgerRow(date="2026-11-20", description="Pago A", amount_cents=-5000, operation_id="opA", sync_status="pending")
    idx1, _ = ledger.append(r1)
    ff.by_ext["mp-opA"] = "777"

    # Row 2: genuinely unsynced
    r2 = LedgerRow(date="2026-11-20", description="Pago B", amount_cents=-7000, operation_id="opB", sync_status="pending")
    idx2, _ = ledger.append(r2)

    # Run two retry_sync calls concurrently -> lock guarantees NO duplicate POST
    res1, res2 = await asyncio.gather(sync.retry_sync(), sync.retry_sync())
    assert ff.created_count == 1
    assert res1[0] + res2[0] == 2

    saved1 = ledger.get_by_id(idx1)
    saved2 = ledger.get_by_id(idx2)
    assert saved1 is not None and saved1.firefly_id == "777" and saved1.sync_status == "synced"
    assert saved2 is not None and saved2.firefly_id == "101" and saved2.sync_status == "synced"


@pytest.mark.asyncio
async def test_sync_service_local_only_and_firefly_first_undo(tmp_path: Path) -> None:
    ledger = Ledger(tmp_path / "undo.sqlite")
    ff = _FakeFirefly()
    sync = SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts={"MP": 1})  # type: ignore[arg-type]

    # Transfer with no counterpart account -> must persist as local_only (NOT overwritten with synced)
    transfer = ParsedExpense(
        amount_cents=20000,
        description="Reserva",
        category="",
        date="2026-11-20",
        account="MP",
        tx_type="transferencia",
    )
    res_tr = await sync.record_expense(transfer)
    assert res_tr.row.sync_status == "local_only"
    assert ledger.get_by_id(res_tr.row._row_index).sync_status == "local_only"  # type: ignore[union-attr]

    # Regular expense synced to Firefly
    exp = ParsedExpense(amount_cents=-15000, description="Sushi", category="Salidas", date="2026-11-20", account="MP")
    res_exp = await sync.record_expense(exp)
    assert res_exp.row.firefly_id == "101"

    # If Firefly delete fails, SQLite entry must stay intact!
    ff.fail_delete = True
    removed_fail, msg_fail = await sync.undo_entry(res_exp.row._row_index)
    assert removed_fail is None
    assert "no se borro del ledger local" in msg_fail.lower()
    assert ledger.get_by_id(res_exp.row._row_index) is not None

    # Once Firefly succeeds, both Firefly and SQLite are deleted
    ff.fail_delete = False
    removed_ok, _ = await sync.undo_entry(res_exp.row._row_index)
    assert removed_ok is not None
    assert ff.deleted_ids == [101]
    assert ledger.get_by_id(res_exp.row._row_index) is None


def test_firefly_transaction_date_preserves_timestamp_and_handles_date_only() -> None:
    assert _firefly_transaction_date("2026-12-11T15:53:00-03:00") == "2026-12-11T15:53:00-03:00"

    naive_dt = _firefly_transaction_date("2026-12-11 15:53")
    assert naive_dt.startswith("2026-12-11T15:53:00")
    assert len(naive_dt) > len("2026-12-11T15:53:00")  # includes timezone offset

    date_only = _firefly_transaction_date("2026-12-11")
    assert date_only.startswith("2026-12-11T00:00:00")

    bad_time = _firefly_transaction_date("2026-12-11 not-a-time")
    assert bad_time.startswith("2026-12-11T00:00:00")

    assert _firefly_transaction_date("not-a-date") == "not-a-date"
