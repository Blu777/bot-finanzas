"""Unit & regression tests for money_utils, cents formatting, fingerprints, and installments."""
from __future__ import annotations

import pytest
from mp_bot.domain.installments import detect_installments, expand_installments
from mp_bot.domain.models import LedgerRow, ParsedExpense, RecordResult
from mp_bot.domain.money import (
    amount_to_cents,
    cents_to_api_amount,
    cents_to_display,
    generate_fingerprint,
    generate_idempotency_key,
    parse_amount_to_cents,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("15000", 1500000),
        ("150.50", 15050),
        ("1.250,50", 125050),
        ("1,250.50", 125050),
        ("1.500", 150000),
        ("0.500", 50),
        ("15k", 1500000),
        ("15.5k", 1550000),
        ("15 lucas", 1500000),
        ("1 palo", 100000000),
        ("$100.50", 10050),
        ("100.50 USD", 10050),
        ("-5000.0", -500000),
        ("150\n200", None),
        ("++150", None),
        ("", None),
        ("1500.500", 150050),
        ("1.2.300", None),
        ("1,2,300", None),
        ("1e999999", None),
        ("1e5", None),
    ],
)
def test_parse_amount_to_cents(raw: str, expected: int | None) -> None:
    assert parse_amount_to_cents(raw) == expected


def test_amount_to_cents_rejects_non_finite() -> None:
    with pytest.raises(ValueError):
        amount_to_cents(float("nan"))
    with pytest.raises(ValueError):
        amount_to_cents(float("inf"))
    with pytest.raises(ValueError):
        amount_to_cents("1e999999")


def test_amount_to_cents_locale_thousands_regression() -> None:
    # P0 regression: '1.500' must be $1,500.00 (150000 cents), NOT $1.50 (150 cents)
    assert amount_to_cents("1.500") == 150000
    assert amount_to_cents("-5000.0") == -500000
    assert amount_to_cents(150) == 15000
    assert amount_to_cents(19.99) == 1999


@pytest.mark.parametrize(
    ("cents", "currency", "expected"),
    [
        (15000, "ARS", "$150.00"),
        (-15000, "ARS", "-$150.00"),
        (1500000, "ARS", "$15,000.00"),
        (10050, "USD", "US$100.50"),
        (-10050, "USD", "-US$100.50"),
        (-2500, "EUR", "-EUR 25.00"),
    ],
)
def test_cents_to_display_sign_placement(cents: int, currency: str, expected: str) -> None:
    assert cents_to_display(cents, currency) == expected


def test_record_result_summary_no_double_negative() -> None:
    row = LedgerRow(
        date="2026-11-20",
        description="Cafe",
        amount_cents=-15000,
        category="Salidas",
        account="MP",
        currency="ARS",
        firefly_id="42",
    )
    summary = RecordResult(action="created", row=row).summary()
    assert "-$150.00" in summary
    assert "-$-" not in summary
    assert "--$" not in summary
    assert cents_to_api_amount(-15000) == "150.00"


def test_fingerprint_does_not_collide_on_prepositions() -> None:
    fp1 = generate_fingerprint("2026-11-20", -10000, "Uber a casa")
    fp2 = generate_fingerprint("2026-11-20", -10000, "Uber para casa")
    assert fp1 != fp2

    fp_same1 = generate_fingerprint("2026-11-20", -10000, "Café Starbucks")
    fp_same2 = generate_fingerprint("2026-11-20", -10000, "cafe starbucks")
    assert fp_same1 == fp_same2

    key1 = generate_idempotency_key("2026-11-20", -10000, "Cafe")
    key2 = generate_idempotency_key("2026-11-20", -10000, "Cafe", currency="ARS")
    key_usd = generate_idempotency_key("2026-11-20", -10000, "Cafe", currency="USD")
    assert key1 == key2 and len(key1) == 32
    assert key1 != key_usd


def test_installments_detection_and_exact_cent_split() -> None:
    assert detect_installments("heladera 300k en 6 cuotas") == (0, 6)
    assert detect_installments("heladera 300k en 6x") == (0, 6)
    assert detect_installments("cuota 2/6 seguro 15000") == (2, 6)
    assert detect_installments("cafe 3500") is None
    assert detect_installments("2x empanadas 5000") is None
    assert detect_installments("3x birras 9000") is None

    # 10000 cents ($100.00) / 3 = 3334 + 3333 + 3333 = 10000 exact!
    exp = ParsedExpense(
        amount_cents=-10000,
        description="Heladera",
        category="Compras online",
        date="2026-01-31",
        account="MP",
        tx_type="gasto",
        installment_total=3,
    )
    parts = expand_installments(exp, 3)
    assert len(parts) == 3
    assert sum(p.amount_cents for p in parts) == -10000
    assert [p.amount_cents for p in parts] == [-3334, -3333, -3333]
    assert [p.date for p in parts] == ["2026-01-31", "2026-02-28", "2026-03-31"]
    assert parts[0].description == "Heladera (Cuota 1/3)"
    assert parts[2].description == "Heladera (Cuota 3/3)"

    with pytest.raises(ValueError):
        expand_installments(exp, 3, start_installment=0)
