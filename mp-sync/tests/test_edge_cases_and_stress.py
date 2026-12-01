"""Stress tests, parser edge cases, legacy CSV migration, and Application lifecycle wiring."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mp_bot.bot.app import build_application
from mp_bot.bot.context import RUNTIME_KEY
from mp_bot.core.config import Settings
from mp_bot.domain.models import LedgerRow
from mp_bot.parser.pipeline import parse_expenses_async
from mp_bot.parser.rules import try_rule_parse_segments
from mp_bot.storage.ledger import Ledger


def test_concurrent_sqlite_inserts_zero_duplicates_zero_errors(tmp_path: Path) -> None:
    db_path = tmp_path / "stress.sqlite"
    Ledger(db_path)  # initialize schema once

    def worker(idx: int) -> tuple[bool, bool]:
        ledger = Ledger(db_path)
        # Every thread tries to insert 1 shared duplicate + 1 unique row
        _, ins_dup = ledger.append(
            LedgerRow(date="2026-11-20", description="Shared Coffee", amount_cents=-350000)
        )
        _, ins_uniq = ledger.append(
            LedgerRow(date="2026-11-20", description=f"Unique Item {idx}", amount_cents=-1000 * (idx + 1))
        )
        return ins_dup, ins_uniq

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(worker, range(20)))

    assert sum(1 for dup, _ in results if dup) == 1
    assert sum(1 for _, uniq in results if uniq) == 20
    assert Ledger(db_path).stats()["entries"] == 21


def test_legacy_csv_migration_to_sqlite(tmp_path: Path) -> None:
    csv_path = tmp_path / "ledger.csv"
    csv_path.write_text(
        "date,description,amount,category,account,tx_type,source,firefly_id\n"
        "2026-10-01,Supermercado,-1500.50,Supermercado,MP,gasto,manual,10\n"
        "2026-10-02,Sueldo,500000,Sueldo,Banco,ingreso,manual,11\n",
        encoding="utf-8",
    )
    ledger = Ledger(csv_path)
    assert ledger.path.suffix == ".sqlite"
    rows = ledger.read_all()
    assert len(rows) == 2
    assert rows[0].amount_cents == -150050
    assert rows[1].amount_cents == 50000000


def test_parser_edge_cases_transfers_dates_and_multi_tx() -> None:
    today = date(2026, 11, 20)  # Friday
    cats = ["Transporte", "Salidas", "Supermercado"]
    aliases = ["MP", "Banco", "Efectivo"]

    # Own-account transfer
    tr = try_rule_parse_segments(
        "pasé 20k de MP a Banco",
        today=today,
        categories=cats,
        account_aliases=aliases,
        default_currency="ARS",
    )
    assert len(tr) == 1
    assert tr[0].tx_type == "transferencia"
    assert tr[0].account == "MP" and tr[0].account_dest == "Banco"
    assert tr[0].amount_cents == 2000000

    # Cash withdrawal -> transfer to Efectivo
    wd = try_rule_parse_segments(
        "saqué 30k del banco",
        today=today,
        categories=cats,
        account_aliases=aliases,
        default_currency="ARS",
    )
    assert len(wd) == 1 and wd[0].tx_type == "transferencia"
    assert wd[0].account == "Banco" and wd[0].account_dest == "Efectivo"

    # Cash deposit -> transfer from Efectivo to Banco
    dep = try_rule_parse_segments(
        "deposité 10k en banco",
        today=today,
        categories=cats,
        account_aliases=aliases,
        default_currency="ARS",
    )
    assert len(dep) == 1 and dep[0].tx_type == "transferencia"
    assert dep[0].account == "Efectivo" and dep[0].account_dest == "Banco"

    # Relative dates: anteayer, invalid date warning, weekday
    ante = try_rule_parse_segments(
        "anteayer 5k cafe", today=today, categories=cats, account_aliases=aliases, default_currency="ARS"
    )
    assert ante[0].date == "2026-11-18"

    inv_date = try_rule_parse_segments(
        "31/02 5k cafe", today=today, categories=cats, account_aliases=aliases, default_currency="ARS"
    )
    assert inv_date[0].date == "2026-11-20" and inv_date[0].needs_confirmation is True

    # Multiple transactions
    multi = try_rule_parse_segments(
        "nafta 15k y peaje 3k", today=today, categories=cats, account_aliases=aliases, default_currency="ARS"
    )
    assert len(multi) == 2
    assert [m.amount_cents for m in multi] == [-1500000, -300000]


@pytest.mark.asyncio
async def test_pipeline_graceful_fallback_when_llm_raises() -> None:
    class _BrokenLLM:
        async def parse_text_expense(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("API down")

    res = await parse_expenses_async(
        "50 usd curso raro",
        llm_client=_BrokenLLM(),
        categories=["Supermercado"],
        account_aliases=["MP"],
        today=date(2026, 11, 20),
        default_currency="ARS",
    )
    assert len(res.transactions) == 1
    assert res.transactions[0].currency == "USD"
    assert res.transactions[0].amount_cents == -5000
    assert res.needs_confirmation is True


@pytest.mark.asyncio
async def test_build_application_wires_di_and_shutdown(tmp_path: Path) -> None:
    closed = False

    class _ClosableFirefly:
        async def get_account(self, aid: int) -> dict[str, Any]:
            return {"id": str(aid), "attributes": {"type": "asset"}}

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    settings = Settings(
        bot_token="123456:test-token",
        allowed_chats=frozenset({100}),
        firefly_url="http://127.0.0.1:8080",
        firefly_token="pat",
        asset_id=1,
        asset_accounts={"default": 1, "MP": 1},
        local_ledger_csv=str(tmp_path / "app.sqlite"),
        heartbeat_file=str(tmp_path / "hb"),
    )
    app = build_application(
        settings,
        firefly=_ClosableFirefly(),  # type: ignore[arg-type]
        validate_on_init=True,
    )
    assert RUNTIME_KEY in app.bot_data
    assert len(app.handlers[0]) == 24
    assert app.post_init is not None
    assert app.post_shutdown is not None
    await app.post_init(app)
    assert Path(settings.heartbeat_file).exists()
    await app.post_shutdown(app)
    assert closed is True
