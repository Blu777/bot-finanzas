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


@pytest.mark.asyncio
async def test_find_transaction_id_by_external_id_exact_match_and_find_duplicate_pagination() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/search/transactions":
            # Return a prefix/substring hit first and the exact match second
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "99",
                            "attributes": {
                                "transactions": [{"external_id": "mp-123456"}]
                            },
                        },
                        {
                            "id": "42",
                            "attributes": {
                                "transactions": [{"external_id": "mp-123"}]
                            },
                        },
                    ]
                },
            )
        if request.url.path == "/api/v1/transactions":
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "data": [
                            {
                                "id": "1",
                                "attributes": {
                                    "transactions": [
                                        {"amount": "10.00", "description": "Otro", "external_id": ""}
                                    ]
                                },
                            }
                        ],
                        "meta": {"pagination": {"total_pages": 2}},
                    },
                )
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "2",
                            "attributes": {
                                "transactions": [
                                    {"amount": "50.00", "description": "Farmacia Central", "external_id": ""}
                                ]
                            },
                        }
                    ],
                    "meta": {"pagination": {"total_pages": 2}},
                },
            )
        return httpx.Response(404)

    client = AsyncFireflyClient(
        "http://firefly.test",
        "token",
        transport=httpx.MockTransport(handler),
    )
    try:
        assert await client.find_transaction_id_by_external_id("mp-123") == "42"
        assert await client.find_transaction_id_by_external_id("mp-999") is None
        # Duplicate is on page 2 -> must be detected via pagination
        assert await client.find_duplicate("2026-11-20", -5000, "Farmacia Central") is True
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_sync_permanent_4xx_does_not_block_retry_queue_and_cross_currency(tmp_path: Path) -> None:
    class _SelectiveFirefly(_FakeFirefly):
        def __init__(self) -> None:
            super().__init__()
            self.fail_on_desc: dict[str, int] = {}

        async def create_transaction(self, payload: dict[str, Any]) -> dict[str, Any]:
            desc = payload["transactions"][0]["description"]
            if desc in self.fail_on_desc:
                code = self.fail_on_desc[desc]
                raise FireflyError(f"HTTP {code}", status_code=code)
            return await super().create_transaction(payload)

    ledger = Ledger(tmp_path / "perm.sqlite")
    ff = _SelectiveFirefly()
    sync = SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts={"MP": 1})  # type: ignore[arg-type]

    # Permanent 422 error -> marked permanent_error, NOT in get_unsynced()
    ff.fail_on_desc["Bad Tx"] = 422
    res_bad = await sync.record_expense(
        ParsedExpense(amount_cents=-1000, description="Bad Tx", category="", date="2026-11-20", account="MP")
    )
    assert res_bad.row.sync_status == "permanent_error"
    assert "422" in res_bad.message
    assert ledger.stats()["unsynced"] == 0
    assert ledger.get_unsynced() == []

    # Transient 503 error -> marked failed, IS in get_unsynced() and retried later
    ff.fail_on_desc["Temp Tx"] = 503
    res_tmp = await sync.record_expense(
        ParsedExpense(amount_cents=-2000, description="Temp Tx", category="", date="2026-11-20", account="MP")
    )
    assert res_tmp.row.sync_status == "failed"
    assert ledger.stats()["unsynced"] == 1

    del ff.fail_on_desc["Temp Tx"]
    ok, failed = await sync.retry_sync()
    assert ok == 1 and failed == 0

    # Cross-currency same-day same-amount same-description -> distinct external_id, both synced
    r_ars = await sync.record_expense(
        ParsedExpense(amount_cents=-10000, description="Suscripcion", category="", date="2026-11-20", account="MP", currency="ARS")
    )
    r_usd = await sync.record_expense(
        ParsedExpense(amount_cents=-10000, description="Suscripcion", category="", date="2026-11-20", account="MP", currency="USD")
    )
    assert r_ars.action == "created" and r_usd.action == "created"
    assert r_ars.row.firefly_id != r_usd.row.firefly_id
    assert r_ars.row.idempotency_key != r_usd.row.idempotency_key


@pytest.mark.asyncio
async def test_sync_concurrency_record_vs_retry_and_undo_local_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ledger = Ledger(tmp_path / "race.sqlite")
    ff = _FakeFirefly()
    sync = SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts={"MP": 1})  # type: ignore[arg-type]

    exp = ParsedExpense(amount_cents=-9000, description="Almuerzo", category="", date="2026-11-20", account="MP")
    res_rec, (ret_ok, ret_fail) = await asyncio.gather(sync.record_expense(exp), sync.retry_sync())
    assert ff.created_count == 1
    assert res_rec.row.sync_status == "synced"
    assert ret_ok == 0 and ret_fail == 0

    # Simulate local SQLite delete failure after Firefly deletion succeeds
    def _boom(_row_id: int) -> LedgerRow | None:
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(ledger, "delete_by_id", _boom)
    removed, msg = await sync.undo_entry(res_rec.row._row_index)
    assert removed is None
    assert "fallo el borrado en el ledger local" in msg.lower()


@pytest.mark.asyncio
async def test_firefly_metadata_single_roundtrip_categories_cache_and_html_guard() -> None:
    calls: list[tuple[str, str]] = []
    fail_categories = False

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET" and request.url.path == "/api/v1/categories":
            if fail_categories:
                return httpx.Response(500, text="Server down")
            return httpx.Response(
                200,
                json={
                    "data": [{"id": "1", "attributes": {"name": "Comida"}}],
                    "meta": {"pagination": {"total_pages": None}},
                },
            )
        if request.method == "POST" and request.url.path == "/api/v1/categories":
            return httpx.Response(200, json={"data": {"id": "2", "attributes": {"name": "Nueva"}}})
        if request.method == "GET" and request.url.path == "/api/v1/transactions/77":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "77",
                        "attributes": {
                            "transactions": [{"transaction_journal_id": "770", "tags": ["mercadopago"]}]
                        },
                    }
                },
            )
        if request.method == "PUT" and request.url.path == "/api/v1/transactions/77":
            return httpx.Response(200, json={"data": {"id": "77"}})
        if request.method == "GET" and request.url.path == "/api/v1/accounts/99":
            return httpx.Response(200, text="<html>Proxy Error</html>")
        return httpx.Response(404)

    client = AsyncFireflyClient(
        "http://firefly.test",
        "token",
        retries=1,
        categories_ttl_s=60.0,
        transport=httpx.MockTransport(handler),
    )
    try:
        # 1. Categories cache: 2 calls -> only 1 HTTP GET (and handles total_pages=None)
        c1 = await client.list_categories()
        c2 = await client.list_categories()
        assert len(c1) == 1 and len(c2) == 1
        assert sum(1 for m, p in calls if m == "GET" and p == "/api/v1/categories") == 1

        # Stale cache fallback when Firefly fails on force_refresh
        fail_categories = True
        c3 = await client.list_categories(force_refresh=True)
        assert len(c3) == 1

        # Creating a category invalidates cache
        fail_categories = False
        await client.get_or_create_category("Nueva")
        await client.list_categories()
        assert sum(1 for m, p in calls if m == "GET" and p == "/api/v1/categories") == 3

        # 2. update_transaction_metadata: single GET + single PUT for category + 2 tags
        await client.update_transaction_metadata(
            77, category_name="Comida", add_tags=("rule-classified", "no-operativo")
        )
        assert sum(1 for m, p in calls if m == "GET" and p == "/api/v1/transactions/77") == 1
        assert sum(1 for m, p in calls if m == "PUT" and p == "/api/v1/transactions/77") == 1

        # 3. Non-JSON 200 response raises FireflyError instead of raw JSONDecodeError
        with pytest.raises(FireflyError, match="no-JSON"):
            await client.get_account(99)
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_installment_group_persistence_and_group_undo(tmp_path: Path) -> None:
    from mp_bot.domain.installments import expand_installments

    ledger = Ledger(tmp_path / "inst.sqlite")
    ff = _FakeFirefly()
    sync = SyncService(ledger=ledger, firefly=ff, asset_id=1, asset_accounts={"MP": 1})  # type: ignore[arg-type]

    base = ParsedExpense(
        amount_cents=-30000,
        description="Teclado",
        category="Compras online",
        date="2026-11-01",
        account="MP",
        installment_total=3,
    )
    parts = expand_installments(base, 3)
    for part in parts:
        res = await sync.record_expense(part)
        assert res.action == "created"

    group_id = parts[0].installment_group
    saved = ledger.find_by_installment_group(group_id)
    assert len(saved) == 3
    assert [r.installment_current for r in saved] == [1, 2, 3]
    assert all(r.installment_total == 3 for r in saved)

    deleted, errors = await sync.undo_installment_group(group_id)
    assert len(deleted) == 3
    assert errors == []
    assert len(ff.deleted_ids) == 3
    assert ledger.find_by_installment_group(group_id) == []


@pytest.mark.asyncio
async def test_firefly_client_additional_endpoints_coverage() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "DELETE" and request.url.path == "/api/v1/transactions/55":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/api/v1/accounts":
            return httpx.Response(200, json={"data": [{"id": "1", "attributes": {"type": "asset", "name": "MP"}}]})
        if request.method == "GET" and request.url.path == "/api/v1/accounts/1":
            return httpx.Response(200, json={"data": {"id": "1", "attributes": {"type": "asset"}}})
        if request.method == "GET" and request.url.path == "/api/v1/accounts/404":
            return httpx.Response(404)
        if request.method == "POST" and request.url.path == "/api/v1/rules":
            return httpx.Response(200, json={"data": {"id": "10", "attributes": {"title": "cafe -> Salidas"}}})
        if request.method == "POST" and request.url.path == "/api/v1/rule-groups/3/trigger":
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/api/v1/search/transactions":
            return httpx.Response(200, json={"data": [{"id": "99"}], "meta": {"pagination": {"total_pages": 1}}})
        return httpx.Response(404)

    client = AsyncFireflyClient("http://firefly.test", "token", transport=httpx.MockTransport(handler))
    try:
        await client.delete_transaction(55)
        assets = await client.list_asset_accounts()
        assert len(assets) == 1
        assert (await client.get_account(1)) is not None
        assert (await client.get_account(404)) is None
        rule = await client.create_keyword_to_category_rule(3, "cafe", "Salidas")
        assert rule["id"] == "10"
        await client.trigger_rule_group(3, start_date="2026-11-01", end_date="2026-11-30")
        found = await client.search_transactions("tag_is:mp", limit=10)
        assert len(found) == 1 and found[0]["id"] == "99"
    finally:
        await client.aclose()
