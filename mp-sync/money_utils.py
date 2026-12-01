"""Safe money handling utilities - integer cents representation.

All financial amounts are stored and calculated as integer cents (1 = $0.01).
This avoids floating point precision issues entirely.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


def parse_amount_to_cents(raw: str) -> int | None:
    """Parse user input (e.g., '15.5k', '1.250,50', '$100.50', '100.50 USD') to integer cents.
    
    Returns None if parsing fails.
    """
    if not raw or not raw.strip():
        return None
    
    s = raw.strip().lower()
    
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
        if suffix in {"palo", "palos"}:
            multiplier = 1_000_000
        else:
            multiplier = 1_000
        s = s[: mult_match.start()].strip()

    s = re.sub(r"\s+", "", s)
    if not s:
        return None

    sign_prefix = ""
    if s[0] in "+-":
        sign_prefix = s[0]
        s = s[1:]
    if not s:
        return None

    # Handle comma vs dot decimal/thousands separators
    if "," in s and "." in s:
        # 1.250,50 -> 1250.50 (comma is decimal); 1,250.50 -> 1250.50 (dot is decimal)
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        parts = s.split(",")
        if multiplier == 1 and len(parts[-1]) == 3 and all(p.isdigit() for p in parts) and parts[0] != "0":
            s = "".join(parts)
        else:
            s = s.replace(",", ".")
    elif "." in s:
        parts = s.split(".")
        if multiplier == 1 and len(parts[-1]) == 3 and all(p.isdigit() for p in parts) and parts[0] != "0":
            s = "".join(parts)

    try:
        decimal_val = Decimal(f"{sign_prefix}{s}")
        return int((decimal_val * 100 * multiplier).to_integral_value(rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError):
        return None


def cents_to_decimal(cents: int) -> Decimal:
    """Convert cents to Decimal for calculations."""
    return Decimal(cents) / Decimal(100)


def cents_to_display(cents: int, currency: str = "ARS") -> str:
    """Format cents for display: 150000 -> '$1,500.00'"""
    abs_cents = abs(cents)
    whole = abs_cents // 100
    frac = abs_cents % 100
    sign = '-' if cents < 0 else ''
    
    # Format with thousands separator
    whole_str = f"{whole:,}"
    result = f"{sign}{whole_str}.{frac:02d}"
    
    if currency == "ARS":
        return f"${result}"
    elif currency == "USD":
        return f"US${result}"
    return f"{currency} {result}"


def cents_to_float_for_display(cents: int) -> float:
    """Convert cents to float ONLY for display/math where precision loss is acceptable."""
    return cents / 100.0


def decimal_to_cents(d: Decimal) -> int:
    """Convert Decimal to cents with proper rounding."""
    return int((d * 100).to_integral_value(rounding=ROUND_HALF_UP))


def normalize_description(desc: str) -> str:
    """Create deterministic normalized description for fingerprinting."""
    import unicodedata
    # Lowercase, strip accents, collapse whitespace
    normalized = unicodedata.normalize('NFD', desc.lower())
    normalized = ''.join(c for c in normalized if unicodedata.category(c) != 'Mn')
    normalized = re.sub(r'\s+', ' ', normalized).strip()
    # Remove filler words that don't distinguish transactions
    fillers = {'el', 'la', 'los', 'las', 'un', 'una', 'de', 'del', 'al', 'en', 'con', 'por', 'para'}
    words = [w for w in normalized.split() if w not in fillers]
    return ' '.join(words)


def generate_fingerprint(date_str: str, cents: int, description: str) -> str:
    """Generate unique transaction fingerprint for duplicate detection."""
    norm_desc = normalize_description(description)
    return f"{date_str}|{cents}|{norm_desc}"


def generate_idempotency_key(date_str: str, cents: int, description: str) -> str:
    """Generate deterministic idempotency key for external API calls.
    
    NOTE: Only uses date, amount, description - NOT account or tx_type.
    This ensures the same transaction gets the same key regardless of
    account inference changes or type classification.
    """
    import hashlib
    # Use fingerprint directly - already normalized
    fingerprint = generate_fingerprint(date_str, cents, description)
    return hashlib.sha256(fingerprint.encode('utf-8')).hexdigest()[:32]
