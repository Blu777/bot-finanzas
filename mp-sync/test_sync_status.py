"""Tests de verificacion para sync_status y recuperacion en Ledger."""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from nl_expense import Ledger, LedgerRow


def test_sync_status_lifecycle() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_sync_debug.sqlite"
        ledger = Ledger(db_path)

        with ledger._db() as conn:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(ledger_entries)").fetchall()}
            assert "sync_status" in columns
            assert "operation_id" in columns

        row = LedgerRow(
            date="2024-01-15",
            description="Test transaction",
            amount_cents=1500,
            category="Test",
            account="Cash",
        )
        assert row.sync_status == "pending"

        idx, was_inserted = ledger.append(row)
        assert was_inserted is True
        assert idx > 0

        stats_before = ledger.stats()
        assert stats_before["entries"] == 1
        assert stats_before["unsynced"] == 1

        ledger.update_row(idx, sync_status="synced", firefly_id="test-123")

        stats_after = ledger.stats()
        assert stats_after["entries"] == 1
        assert stats_after["unsynced"] == 0

        entries = ledger.recent_entries(1)
        assert len(entries) == 1
        assert entries[0].sync_status == "synced"
        assert entries[0].firefly_id == "test-123"


if __name__ == "__main__":
    test_sync_status_lifecycle()
    print("All sync_status tests passed!")
