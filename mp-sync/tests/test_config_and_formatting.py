"""Tests for Settings, account alias resolution, HTML formatting, chunking, and error sanitization."""
from __future__ import annotations

import pytest
from mp_bot.bot.formatting import (
    chunk_lines,
    code,
    format_balances,
    format_ledger_rows,
    format_parse_preview,
    format_period_summary,
    pre,
    sanitize_error,
)
from mp_bot.clients.firefly import FireflyError
from mp_bot.core.config import (
    DEFAULT_GEMINI_MODEL,
    Settings,
    parse_asset_account_map,
    resolve_asset_account_id,
)
from mp_bot.domain.models import LedgerRow, ParsedExpense


def test_settings_from_env_valid_and_defaults() -> None:
    env = {
        "TELEGRAM_BOT_TOKEN": " 123:abc ",
        "TELEGRAM_ALLOWED_CHATS": "111, 222",
        "FIREFLY_URL": "http://firefly:8080/",
        "FIREFLY_PERSONAL_TOKEN": "pat-xyz",
        "FIREFLY_ASSET_ACCOUNT_ID": "3",
        "FIREFLY_ASSET_ACCOUNTS": "Efectivo:1, Banco:2, MP:3, Malo:abc, Neg:-5",
        "CURRENCY": "usd",
        "SYNC_INTERVAL_SECONDS": "120",
        "MAX_UPLOAD_BYTES": "2048",
        "MAX_IMPORT_ROWS": "500",
    }
    cfg = Settings.from_env(env)
    assert cfg.bot_token == "123:abc"
    assert cfg.allowed_chats == frozenset({111, 222})
    assert cfg.firefly_url == "http://firefly:8080"
    assert cfg.asset_id == 3
    assert cfg.asset_accounts == {"default": 3, "Efectivo": 1, "Banco": 2, "MP": 3}
    assert cfg.currency == "USD"
    assert cfg.gemini_model == DEFAULT_GEMINI_MODEL
    assert cfg.sync_interval_seconds == 120
    assert cfg.max_upload_bytes == 2048
    assert cfg.max_import_rows == 500


def test_settings_from_env_rejects_invalid_values() -> None:
    with pytest.raises(OSError, match="Configuracion del bot invalida"):
        Settings.from_env(
            {
                "TELEGRAM_ALLOWED_CHATS": "not_an_int",
                "FIREFLY_ASSET_ACCOUNT_ID": "0",
                "SYNC_INTERVAL_SECONDS": "-10",
                "MAX_UPLOAD_BYTES": "abc",
            }
        )


def test_account_alias_resolution() -> None:
    amap = parse_asset_account_map("Efectivo:1,Banco Galicia:2,MP:3", default_asset_id=3)
    assert resolve_asset_account_id("efectivo", amap, default_asset_id=3) == 1
    assert resolve_asset_account_id("Mercado Pago ARS", amap, default_asset_id=3) == 3
    assert resolve_asset_account_id("Galicia", amap, default_asset_id=3) == 2
    assert resolve_asset_account_id("desconocida", amap, default_asset_id=3) == 3
    assert resolve_asset_account_id("", None, default_asset_id=9) == 9


def test_html_escaping_and_chunking() -> None:
    assert pre("<script>alert('x')</script>") == "<pre>&lt;script&gt;alert(&#x27;x&#x27;)&lt;/script&gt;</pre>"
    assert code("a & b") == "<code>a &amp; b</code>"

    long_line = "x" * 120
    chunks = chunk_lines(f"line1\n{long_line}\nline3", max_chars=50)
    assert all(len(c) <= 50 for c in chunks)
    assert "".join(c.replace("\n", "") for c in chunks) == f"line1{long_line}line3"


@pytest.mark.parametrize(
    ("exc", "expected_substr"),
    [
        (FireflyError("secret", status_code=401), "autenticacion rechazada"),
        (FireflyError("secret", status_code=403), "autenticacion rechazada"),
        (FireflyError("secret", status_code=404), "recurso no encontrado"),
        (FireflyError("secret", status_code=422), "422"),
        (FireflyError("secret", status_code=502), "502"),
        (FireflyError("http://10.0.0.1/token", status_code=None), "no se pudo comunicar"),
        (ValueError("CSV invalido"), "csv invalido"),
        (RuntimeError("internal stack trace"), "error interno"),
    ],
)
def test_sanitize_error_variants(exc: Exception, expected_substr: str) -> None:
    msg = sanitize_error(exc)
    assert expected_substr in msg.lower()
    assert "10.0.0.1" not in msg
    assert "secret" not in msg


def test_formatters_edge_cases() -> None:
    assert format_ledger_rows([]) == "Sin resultados."
    rows = [
        LedgerRow(date="2026-11-01", description="A", amount_cents=-5000, currency="ARS", _row_index=1, firefly_id="9"),
        LedgerRow(date="2026-11-02", description="B", amount_cents=10000, currency="USD", tx_type="ingreso", _row_index=2),
        LedgerRow(date="2026-11-03", description="C", amount_cents=20000, currency="ARS", tx_type="transferencia", _row_index=3),
    ]
    rendered = format_ledger_rows(rows)
    assert "#1 2026-11-01 -$50.00 A [sin categoria] ff#9" in rendered
    assert "#2 2026-11-02 +US$100.00 B" in rendered
    assert "#3 2026-11-03 =>$200.00 C" in rendered

    assert "No hay cuentas asset activas" in format_balances([{"id": "1", "attributes": {"active": False}}])
    bal_text = format_balances(
        [
            {"id": "1", "attributes": {"name": "MP", "active": True, "current_balance": "100.50", "currency_code": "ARS"}},
            {"id": "2", "attributes": {"name": "USD", "active": True, "current_balance": "bad", "currency_code": "USD"}},
        ]
    )
    assert "MP: $100.50" in bal_text
    assert "USD: US$0.00" in bal_text
    assert "Total ARS: $100.50" in bal_text

    preview = format_parse_preview(
        [
            ParsedExpense(
                amount_cents=-30000000,
                description="Heladera",
                category="Compras online",
                date="2026-11-01",
                account="MP",
                installment_total=6,
                warnings=["W1"],
            )
        ],
        ["W1", "W2"],
    )
    assert "[6 cuotas]" in preview
    assert preview.count("! W1") == 1
    assert "! W2" in preview

    empty_summary = format_period_summary("mes", "2026-11-01", "2026-11-30", {})
    assert "Sin movimientos registrados" in empty_summary
