"""Safe money handling utilities using integer cents (1 = $0.01) and Decimal ROUND_HALF_UP."""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_MAX_AMOUNT_UNITS = Decimal("1000000000000")  # 1e12 units max (anti-DoS)


def _is_valid_thousands_group(parts: list[str]) -> bool:
    return (
        len(parts) >= 2
        and all(p.isdigit() for p in parts)
        and 1 <= len(parts[0]) <= 3
        and parts[0] != "0"
        and all(len(p) == 3 for p in parts[1:])
    )


def decimal_to_cents(d: Decimal) -> int:
    """Convert Decimal to integer cents with deterministic ROUND_HALF_UP."""
    if not d.is_finite():
        raise ValueError(f"Monto no finito: {d!r}")
    return int((d * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))


def parse_amount_to_cents(raw: str) -> int | None:
    """Parse user or CSV input (e.g. '15.5k', '1.250,50', '1.500', '$100.50') to integer cents.

    Returns None if parsing fails.
    """
    if not raw or not raw.strip():
        return None

    s = raw.strip().lower()
    if "\n" in s or "\r" in s:
        return None

    # Remove currency tokens and symbols cleanly before parsing numbers
    s = re.sub(r"\b(?:u\$s|us\$|usd|ars|pesos?|d[oó]lares?)\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"(?:u\$s|us\$|[$€£¥])", "", s, flags=re.IGNORECASE)
    s = s.strip()
    if not s:
        return None

    # Extract optional multiplier suffix
    multiplier = 1
    mult_match = re.search(r"\s*(palos?|lucas?|mil|k)$", s)
    if mult_match:
        suffix = mult_match.group(1)
        multiplier = 1_000_000 if suffix in {"palo", "palos"} else 1_000
        s = s[: mult_match.start()].strip()

    s = re.sub(r"\s+", "", s)
    if not s:
        return None

    sign_prefix = ""
    if s[0] in "+-":
        sign_prefix = s[0]
        s = s[1:]
    if not s or s[0] in "+-" or "e" in s:
        return None

    # Handle comma vs dot decimal/thousands separators
    if "," in s and "." in s:
        # 1.250,50 -> 1250.50 (comma is decimal); 1,250.50 -> 1250.50 (dot is decimal)
        if s.rfind(",") > s.rfind("."):
            int_part, _, frac_part = s.rpartition(",")
            int_parts = int_part.split(".")
            if not (_is_valid_thousands_group(int_parts) and frac_part.isdigit()):
                return None
            s = f"{''.join(int_parts)}.{frac_part}"
        else:
            int_part, _, frac_part = s.rpartition(".")
            int_parts = int_part.split(",")
            if not (_is_valid_thousands_group(int_parts) and frac_part.isdigit()):
                return None
            s = f"{''.join(int_parts)}.{frac_part}"
    elif "," in s:
        parts = s.split(",")
        if multiplier == 1 and _is_valid_thousands_group(parts):
            s = "".join(parts)
        elif len(parts) == 2 and (parts[0].isdigit() or parts[0] == "") and parts[1].isdigit():
            s = f"{parts[0]}.{parts[1]}"
        else:
            return None
    elif "." in s:
        parts = s.split(".")
        if multiplier == 1 and _is_valid_thousands_group(parts):
            s = "".join(parts)
        elif not (len(parts) == 2 and (parts[0].isdigit() or parts[0] == "") and parts[1].isdigit()):
            return None

    try:
        decimal_val = Decimal(f"{sign_prefix}{s}")
        if not decimal_val.is_finite():
            return None
        scaled = decimal_val * Decimal(multiplier)
        if abs(scaled) > _MAX_AMOUNT_UNITS:
            return None
        return int((scaled * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, OverflowError):
        return None


def amount_to_cents(value: str | int | float | Decimal | None) -> int:
    """Convert any numeric or locale-formatted string value into exact integer cents.

    Note: for strings, delegates to parse_amount_to_cents FIRST so locale thousands
    separators like '1.500' become 150000 cents ($1,500.00) instead of 150 cents ($1.50).
    """
    if value is None or isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value * 100
    if isinstance(value, Decimal):
        return decimal_to_cents(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"Monto no finito: {value!r}")
        return decimal_to_cents(Decimal(str(value)))

    raw = str(value).strip()
    if not raw:
        return 0

    parsed = parse_amount_to_cents(raw)
    if parsed is not None:
        return parsed

    raise ValueError(f"Monto invalido: {raw!r}")


def cents_to_decimal(cents: int) -> Decimal:
    """Convert cents to Decimal for calculations."""
    return Decimal(cents) / Decimal(100)


def cents_to_api_amount(cents: int) -> str:
    """Format absolute integer cents as '150.50' for Firefly III API."""
    return str(
        (Decimal(abs(cents)) / Decimal(100)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    )


def cents_to_display(cents: int, currency: str = "ARS") -> str:
    """Format cents for display with sign before currency symbol: -15000 -> '-$150.00'."""
    abs_cents = abs(cents)
    whole = abs_cents // 100
    frac = abs_cents % 100
    sign = "-" if cents < 0 else ""
    number = f"{whole:,}.{frac:02d}"

    curr = (currency or "ARS").strip().upper()
    if curr == "ARS":
        return f"{sign}${number}"
    if curr == "USD":
        return f"{sign}US${number}"
    return f"{sign}{curr} {number}"


def cents_to_float_for_display(cents: int) -> float:
    """Legacy helper: convert cents to float ONLY for display/compatibility."""
    return cents / 100.0


def normalize_description(desc: str) -> str:
    """Create deterministic normalized description for fingerprinting.

    Preserves meaningful prepositions/words (e.g., 'a' vs 'para', 'del' vs 'al')
    to avoid false-positive fingerprint collisions between distinct transactions.
    """
    normalized = unicodedata.normalize("NFD", (desc or "").lower())
    normalized = "".join(c for c in normalized if unicodedata.category(c) != "Mn")
    normalized = re.sub(r"[^\w\s]", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def generate_fingerprint(
    date_str: str,
    cents: int,
    description: str,
    *,
    currency: str = "",
    occurrence: int = 0,
) -> str:
    """Generate deterministic transaction fingerprint for duplicate detection."""
    norm_desc = normalize_description(description)
    base = f"{date_str}|{cents}|{norm_desc}"
    if currency and currency.upper() != "ARS":
        base = f"{base}|{currency.upper()}"
    if occurrence > 0:
        base = f"{base}|#{occurrence}"
    return base


def generate_idempotency_key(
    date_str: str,
    cents: int,
    description: str,
    *,
    currency: str = "",
    salt: str = "",
) -> str:
    """Generate deterministic 32-char SHA256 idempotency key for Firefly external_id."""
    fingerprint = generate_fingerprint(date_str, cents, description, currency=currency)
    if salt:
        fingerprint = f"{fingerprint}|{salt}"
    return hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:32]
