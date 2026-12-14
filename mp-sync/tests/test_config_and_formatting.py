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


def test_secret_redacting_filter_redacts_tokens_and_urls() -> None:
    import logging

    from mp_bot.core.logging import SecretRedactingFilter

    flt = SecretRedactingFilter(["my-super-secret-pat", "AIzaFakeGeminiKey123456"])
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg=(
            "POST https://api.telegram.org/bot123456:ABCdefGHIjklMNOpqrSTUvwxYZ/getUpdates "
            "Bearer my-super-secret-pat ?key=AIzaFakeGeminiKey123456"
        ),
        args=(),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    rendered = rec.getMessage()
    assert "ABCdefGHIjklMNOpqrSTUvwxYZ" not in rendered
    assert "my-super-secret-pat" not in rendered
    assert "AIzaFakeGeminiKey123456" not in rendered
    assert "[REDACTED]" in rendered


@pytest.mark.asyncio
async def test_guard_message_rate_limits_unauthorized_chats_and_heartbeat_checks_updater(
    tmp_path: object,
) -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from mp_bot.bot.app import _job_heartbeat
    from mp_bot.bot.context import RUNTIME_KEY
    from mp_bot.bot.security import RateLimiter, guard_message

    assert isinstance(tmp_path, Path)

    replies: list[str] = []

    class _Msg:
        async def reply_text(self, text: str) -> None:
            replies.append(text)

    update = SimpleNamespace(
        effective_chat=SimpleNamespace(id=999999),
        effective_user=SimpleNamespace(id=888888),
        message=_Msg(),
    )
    limiter = RateLimiter(min_interval_s=60.0)
    assert await guard_message(update, allowed_chats=frozenset({111}), rate_limiter=limiter) is False  # type: ignore[arg-type]
    assert await guard_message(update, allowed_chats=frozenset({111}), rate_limiter=limiter) is False  # type: ignore[arg-type]
    # Second rapid spam attempt from unauthorized chat is dropped silently without replying
    assert len(replies) == 1

    hb_file = tmp_path / "hb"
    runtime = SimpleNamespace(settings=SimpleNamespace(heartbeat_file=str(hb_file)))

    # Updater stopped -> must NOT write heartbeat
    ctx_stopped = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={RUNTIME_KEY: runtime},
            updater=SimpleNamespace(running=False),
        )
    )
    await _job_heartbeat(ctx_stopped)  # type: ignore[arg-type]
    assert not hb_file.exists()

    # Updater running -> writes heartbeat atomically
    ctx_running = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={RUNTIME_KEY: runtime},
            updater=SimpleNamespace(running=True),
        )
    )
    await _job_heartbeat(ctx_running)  # type: ignore[arg-type]
    assert hb_file.exists() and hb_file.read_text(encoding="utf-8").strip().isdigit()


def test_truncate_pre_sanitize_decode_and_pending_store_guards() -> None:
    import json

    from mp_bot.bot.formatting import TELEGRAM_MAX_LEN, truncate_pre
    from mp_bot.bot.security import PendingStore

    # Heavy HTML expansion ('&' -> '&amp;') must still stay <= 4096 chars
    huge = "&<>\"'" * 2000
    out = truncate_pre(huge, prefix="Encabezado:\n")
    assert len(out) <= TELEGRAM_MAX_LEN
    assert out.endswith("</pre>")

    # UnicodeDecodeError & JSONDecodeError must not leak raw codec/parser messages
    u_err = UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
    assert "invalid start byte" not in sanitize_error(u_err)
    try:
        json.loads("{bad")
    except json.JSONDecodeError as j_err:
        assert "Expecting property name" not in sanitize_error(j_err)

    # PendingStore validates expected_kind and blocks in_flight double-clicks
    store = PendingStore(ttl_seconds=60.0)
    act = store.create(kind="nl_confirm", chat_id=1, user_id=2, message_id=10, payload={})
    bad, err = store.get(act.token, chat_id=1, user_id=2, expected_kind="undo_select")
    assert bad is None and "invalida" in err.lower()

    act.in_flight = True
    dup, err2 = store.get(act.token, chat_id=1, user_id=2, expected_kind="nl_confirm")
    assert dup is None and "en curso" in err2.lower()


@pytest.mark.asyncio
async def test_guard_callback_validate_accounts_and_background_sync_job(tmp_path: object) -> None:
    from pathlib import Path
    from types import SimpleNamespace

    from mp_bot.bot.app import _job_sync_unsynced, _validate_asset_accounts
    from mp_bot.bot.context import RUNTIME_KEY
    from mp_bot.bot.security import RateLimiter, guard_callback
    from mp_bot.domain.models import LedgerRow
    from mp_bot.storage.ledger import Ledger

    assert isinstance(tmp_path, Path)

    # 1. guard_callback rejects unauthorized chat and rate-limits rapid spam
    answers: list[str] = []

    class _Query:
        async def answer(self, text: str = "", show_alert: bool = False) -> None:
            answers.append(text)

    upd = SimpleNamespace(
        callback_query=_Query(),
        effective_chat=SimpleNamespace(id=777),
        effective_user=SimpleNamespace(id=888),
    )
    limiter = RateLimiter(min_interval_s=60.0)
    assert await guard_callback(upd, allowed_chats=frozenset({111}), rate_limiter=limiter) is False  # type: ignore[arg-type]
    assert await guard_callback(upd, allowed_chats=frozenset({111}), rate_limiter=limiter) is False  # type: ignore[arg-type]
    assert len(answers) == 1

    # 2. _validate_asset_accounts rejects missing or non-asset accounts
    class _FakeFFAcc:
        def __init__(self, resp: dict[str, object] | None):
            self.resp = resp

        async def get_account(self, _aid: int) -> dict[str, object] | None:
            return self.resp

    rt_missing = SimpleNamespace(
        settings=SimpleNamespace(asset_id=1, asset_accounts={"MP": 1}),
        firefly=_FakeFFAcc(None),
    )
    with pytest.raises(RuntimeError, match="no existe"):
        await _validate_asset_accounts(rt_missing)  # type: ignore[arg-type]

    rt_wrong_type = SimpleNamespace(
        settings=SimpleNamespace(asset_id=1, asset_accounts={"MP": 1}),
        firefly=_FakeFFAcc({"attributes": {"type": "expense"}}),
    )
    with pytest.raises(RuntimeError, match="no 'asset'"):
        await _validate_asset_accounts(rt_wrong_type)  # type: ignore[arg-type]

    # 3. _job_sync_unsynced triggers retry_sync when unsynced > 0
    ledger = Ledger(tmp_path / "job.sqlite")
    ledger.append(LedgerRow(date="2026-11-20", description="Pend", amount_cents=-1000))
    called = {"limit": 0}

    class _FakeSync:
        async def retry_sync(self, *, limit: int = 50) -> tuple[int, int]:
            called["limit"] = limit
            return (1, 0)

    ctx = SimpleNamespace(
        application=SimpleNamespace(
            bot_data={RUNTIME_KEY: SimpleNamespace(ledger=ledger, sync=_FakeSync())}
        )
    )
    await _job_sync_unsynced(ctx)  # type: ignore[arg-type]
    assert called["limit"] == 20


def test_rate_limiter_allows_first_call_when_monotonic_below_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    from mp_bot.bot.security import RateLimiter

    monkeypatch.setattr(time, "monotonic", lambda: 10.0)
    limiter = RateLimiter(min_interval_s=60.0)
    assert limiter.check(1, 2) is True
    assert limiter.check(1, 2) is False

