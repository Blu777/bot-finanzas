"""Rule-based natural language expense parser (zero network calls, exact Decimal math)."""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from mp_bot.domain.installments import detect_installments
from mp_bot.domain.models import ParsedExpense
from mp_bot.domain.money import decimal_to_cents
from mp_bot.parser.mp_classifier import classify_mp_movement

_AMOUNT_TOKEN_RE = re.compile(
    r"(?:^|(?<=\s))"
    r"(?P<currency_before>u\$s|us\$|usd|ars|\$)?"
    r"\s*"
    r"(?P<sign>[+-])?"
    r"\s*"
    r"(?P<number>\d+(?:[.,]\d{3})*(?:[.,]\d+)?|\d+)"
    r"\s*"
    r"(?P<multiplier>k|lucas?|mil|palo|palos)?"
    r"\s*"
    r"(?P<currency_after>u\$s|us\$|usd|ars|pesos?|d[oó]lares?)?"
    r"(?=\s|$|[,;.!?])",
    re.IGNORECASE,
)
_DATE_WORDS_RE = re.compile(
    r"\b(hoy|ayer|anteayer|ma[nñ]ana|lunes|martes|mi[eé]rcoles|jueves|viernes|s[aá]bado|domingo)\b",
    re.IGNORECASE,
)
_DATE_SLASH_RE = re.compile(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b")
_CONNECTOR_RE = re.compile(
    r"(?:\s*(?:,(?!\d)|;)\s*|\s+(?:y|e|adem[aá]s|tambi[eé]n)\s+)",
    re.IGNORECASE,
)
_TRANSFER_BETWEEN_RE = re.compile(r"\b(?:de|desde)\s+(.+?)\s+(?:a|hacia)\s+(.+)$", re.IGNORECASE)
_INCOME_RE = re.compile(
    r"\b(?:me\s+entr(?:o|ó|aron)|cobr[eé]|recib[ií]|me\s+pagaron|sueldo|honorarios|ingreso)\b",
    re.IGNORECASE,
)
_EXPENSE_RE = re.compile(
    r"\b(?:gast[eé]|pagu[eé]|compr[eé]|mand[eé]|transfer[ií]\s+a)\b",
    re.IGNORECASE,
)
_TRANSFER_RE = re.compile(
    r"\b(?:transfer(?:i|í|encia)|pas[eé]|mov[ií]|retir[eé]|saqu[eé]|extracci[oó]n|deposit[eé])\b",
    re.IGNORECASE,
)
_INSTALLMENTS_NOISE_RE = re.compile(
    r"\b(?:en\s+)?(\d{1,2})\s*cuotas?\b|\ben\s+(\d{1,2})\s*x\b|\bcuotas?\s+(\d{1,2})\s*/\s*(\d{1,2})\b",
    re.IGNORECASE,
)

# Ordered from most specific / contextual to most general to prevent mis-categorization.
_CATEGORY_HINTS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    # 1. Explicit context overrides (gifts, bass/music, work meals, delivery apps)
    (("regalo", "regalos", "cumple", "cumpleanos", "flores"), ("Regalos",)),
    (
        (
            "sala de ensayo",
            "ensayo",
            "clase bajo",
            "clases bajo",
            "cuerdas bajo",
        ),
        ("Bajo",),
    ),
    (
        (
            "hestia",
            "toldito",
            "vianda",
            "almuerzo trabajo",
            "comida trabajo",
            "facturas trabajo",
            "cafe trabajo",
            "merienda trabajo",
            "desayuno trabajo",
            "almuerzo oficina",
            "comida oficina",
            "almuerzo laburo",
            "comida laburo",
        ),
        ("Comida Trabajo",),
    ),
    (("delivery", "rappi", "pedidosya", "pedidos ya", "glovo"), ("Delivery",)),
    # 2. Specific subscriptions before generic online shopping (e.g. 'amazon prime' before 'amazon')
    (
        (
            "netflix",
            "spotify",
            "disney",
            "hbo",
            "hbo max",
            "amazon prime",
            "youtube premium",
            "icloud",
            "openai",
            "chatgpt",
            "claude",
            "cursor",
            "mercado libre plus",
            "meli plus",
        ),
        ("Suscripciones", "Subscripciones", "Servicios"),
    ),
    (("mercadolibre", "mercado libre", "meli", "amazon", "aliexpress", "tiendamia", "shein"), ("Compras online",)),
    # 3. Specific sports before general sports ('cancha futbol' / 'reserva cancha' -> Futbol, not Deportes)
    (
        ("futbol", "cancha futbol", "cancha de futbol", "reserva cancha", "partido", "pelota", "botines", "cuota futbol"),
        ("Futbol",),
    ),
    (
        ("gym", "gimnasio", "cancha", "pileta", "natacion", "deporte", "padel", "tenis", "fitness", "entrenador personal"),
        ("Deportes", "Entrenamiento y Deporte"),
    ),
    # 4. Utilities / Telecom / Services (specific phrases to avoid colliding with 'agua' bottle or 'Personal' category)
    (
        (
            "factura luz",
            "boleta luz",
            "luz",
            "edesur",
            "edenor",
            "factura gas",
            "boleta gas",
            "gas",
            "metrogas",
            "factura agua",
            "boleta agua",
            "aysa",
            "aguas argentinas",
            "internet",
            "fibertel",
            "telecentro",
            "flow",
            "personal flow",
            "factura personal",
            "linea personal",
            "movistar",
            "claro",
            "tuenti",
            "celular",
            "lavadero",
            "gasista",
            "impresion",
            "tarjeta de credito",
        ),
        ("Servicios", "Servicios publicos"),
    ),
    # 5. Transport
    (
        (
            "uber",
            "cabify",
            "didi",
            "taxi",
            "nafta",
            "ypf",
            "shell",
            "axion",
            "peaje",
            "sube",
            "colectivo",
            "subte",
            "tren",
            "estacionamiento",
            "cochera",
        ),
        ("Transporte",),
    ),
    # 6. Eating out, ice cream, cafes, bars, nights out
    (
        (
            "sushi",
            "restaurant",
            "restaurante",
            "pizzeria",
            "pizza",
            "empanadas",
            "hamburguesa",
            "hamburgueseria",
            "mcdonalds",
            "burger king",
            "cafe",
            "cafeteria",
            "jardin cafe",
            "cloe",
            "starbucks",
            "havanna",
            "bar",
            "birra",
            "birras",
            "cerveza",
            "vodka",
            "asado",
            "restoran",
            "bodegon",
            "cantina",
            "parrilla",
            "helado",
            "helados",
            "heladeria",
            "portico",
            "freddo",
            "luccianos",
            "rapanui",
            "grido",
            "pasteleria",
            "merienda",
            "postre",
            "medialunas",
            "facturas",
            "cine",
            "teatro",
            "boliche",
            "ropero",
            "entradas",
            "recital",
        ),
        ("Salidas", "Alimentos y Gastronomía"),
    ),
    # 7. Groceries / Supermarket (avoid bare 'dia' which collides with 'buen dia' / 'dia del padre')
    (
        (
            "super",
            "supermercado",
            "super dia",
            "supermercado dia",
            "chino",
            "verduleria",
            "verdulero",
            "carniceria",
            "pescaderia",
            "fiambreria",
            "fiambre",
            "dietetica",
            "almacen",
            "kiosco",
            "mayorista",
            "carrefour",
            "coto",
            "disco",
            "jumbo",
            "vea",
            "changomas",
            "pan",
            "leche",
            "huevos",
            "queso",
            "yerba",
            "arroz",
            "fideos",
            "pollo",
            "carne",
            "verdura",
            "fruta",
            "mayonesa",
            "salsa",
            "shampoo",
            "agua mineral",
        ),
        ("Supermercado", "Alimentos y Almacén"),
    ),
    # 8. Hardware / Ferreteria
    (
        (
            "ferreteria",
            "pilas",
            "tomacorriente",
            "tomacorrientes",
            "cinta aisladora",
            "destornillador",
            "tornillos",
            "enchufe",
            "bombilla",
        ),
        ("Ferreteria",),
    ),
    # 9. Personal care, pharmacy, health
    (
        ("peluqueria", "peluquero", "barberia", "barbero", "corte de pelo", "estetica", "perfumeria", "perfume", "perfumes", "cuota pc"),
        ("Personal", "Perfumería y Cuidado Personal"),
    ),
    (
        ("farmacia", "farma", "medicamento", "remedio", "farmacity", "minoxidil", "preservativos", "afeitadora", "alcohol", "serum"),
        ("Farmacia", "Salud y Farmacia"),
    ),
    (
        ("medico", "doctor", "clinica", "hospital", "laboratorio", "dentista", "odontologo", "psicologo", "prepaga", "obra social", "osde", "swiss medical"),
        ("Salud",),
    ),
    # 10. Housing, internal movements, finance, education, clothing
    (("alquiler", "expensas", "consorcio"), ("Alquiler+Expensas", "Vivienda")),
    (("dinero reservado", "dinero retirado", "mp a efectivo", "retiro efectivo"), ("Movimientos Internos",)),
    (("prestamo", "cuota prestamo", "devolucion prestamo", "creditos de mercado pago"), ("Prestamos",)),
    (("inversion", "bull market", "plazo fijo", "fci", "cedear", "cripto", "bitcoin", "btc", "bono", "mep", "dolar mep", "cambio dolares", "rendimientos"), ("Inversiones",)),
    (("sueldo", "honorarios", "cobro", "salario", "aguinaldo"), ("Sueldo",)),
    (("curso", "libro", "libros", "universidad", "facultad", "clases", "udemy", "coursera"), ("Educación",)),
    (("ropa", "remera", "pantalon", "zapatillas", "campera", "buzo", "zara", "adidas", "nike"), ("Ropa",)),
)

_CURRENCY_ALIASES = {
    "$": "ARS",
    "ars": "ARS",
    "peso": "ARS",
    "pesos": "ARS",
    "usd": "USD",
    "us$": "USD",
    "u$s": "USD",
    "dolar": "USD",
    "dolares": "USD",
}
_MULTIPLIERS = {
    "k": Decimal("1000"),
    "luca": Decimal("1000"),
    "lucas": Decimal("1000"),
    "mil": Decimal("1000"),
    "palo": Decimal("1000000"),
    "palos": Decimal("1000000"),
}
_WEEKDAYS = {
    "lunes": 0,
    "martes": 1,
    "miercoles": 2,
    "jueves": 3,
    "viernes": 4,
    "sabado": 5,
    "domingo": 6,
}


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn"
    )


def _is_valid_thousands_group(parts: list[str]) -> bool:
    return (
        len(parts) >= 2
        and all(p.isdigit() for p in parts)
        and 1 <= len(parts[0]) <= 3
        and parts[0] != "0"
        and all(len(p) == 3 for p in parts[1:])
    )


def _decimal_from_locale(raw: str, *, has_multiplier: bool = False) -> Decimal | None:
    s = raw.strip()
    if not s:
        return None
    if "." in s and "," in s:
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
    elif "." in s:
        parts = s.split(".")
        if not has_multiplier and _is_valid_thousands_group(parts):
            s = "".join(parts)
        elif not (len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit()):
            return None
    elif "," in s:
        parts = s.split(",")
        if not has_multiplier and _is_valid_thousands_group(parts):
            s = "".join(parts)
        elif len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            s = f"{parts[0]}.{parts[1]}"
        else:
            return None
    try:
        dec = Decimal(s)
        return dec if dec.is_finite() else None
    except InvalidOperation:
        return None


def _canonical_currency(raw: str, default_currency: str) -> str:
    return _CURRENCY_ALIASES.get(_strip_accents(raw.strip().lower()), default_currency.upper())


def _title_description(value: str) -> str:
    value = re.sub(
        r"\b(?:gaste|gasté|pague|pagué|compre|compré|en|con|por|hoy|ayer|anteayer)\b",
        " ",
        value,
        flags=re.IGNORECASE,
    )
    value = re.sub(r"\s+", " ", value).strip(" -:,.")
    return value.title() if value else "Movimiento"


def _resolve_relative_date(text: str, today: date) -> tuple[str, list[str], bool]:
    warnings: list[str] = []
    lower = text.lower()
    if re.search(r"\banteayer\b", lower):
        return (today - timedelta(days=2)).isoformat(), warnings, False
    if re.search(r"\bayer\b", lower):
        return (today - timedelta(days=1)).isoformat(), warnings, False
    if re.search(r"\bma[nñ]ana\b", lower):
        warnings.append("Fecha futura detectada.")
        return (today + timedelta(days=1)).isoformat(), warnings, True
    m = _DATE_SLASH_RE.search(text)
    if m:
        day, month = int(m.group(1)), int(m.group(2))
        year_raw = m.group(3)
        year = today.year if not year_raw else int(year_raw)
        if year < 100:
            year += 2000
        try:
            parsed = date(year, month, day)
            return parsed.isoformat(), warnings, parsed > today
        except ValueError:
            warnings.append("Fecha invalida; use hoy.")
            return today.isoformat(), warnings, True
    norm = _strip_accents(lower)
    for name, weekday in _WEEKDAYS.items():
        if re.search(rf"\b{re.escape(name)}\b", norm):
            delta = (today.weekday() - weekday) % 7
            if delta == 0:
                warnings.append("Dia de semana ambiguo; use hoy.")
            return (today - timedelta(days=delta)).isoformat(), warnings, delta == 0
    return today.isoformat(), warnings, False


def _find_account_alias(text: str, account_aliases: list[str]) -> str:
    norm = _strip_accents(text.lower())
    for alias in sorted(account_aliases, key=len, reverse=True):
        if alias == "default":
            continue
        needle = _strip_accents(alias.lower())
        if needle and re.search(rf"\b{re.escape(needle)}\b", norm):
            return alias
    return ""


def canonical_category(description: str, categories: list[str]) -> str:
    if not categories:
        return ""
    by_lower = {c.lower(): c for c in categories}
    mp_cls = classify_mp_movement(description)
    if mp_cls.categoria and mp_cls.categoria.lower() in by_lower:
        return by_lower[mp_cls.categoria.lower()]
    desc_norm = _strip_accents(description.lower())
    # Evaluate ordered specific hints BEFORE generic category-name substring match
    # so phrases like 'factura personal' -> Servicios (not 'Personal') and
    # 'almuerzo trabajo pollo' -> Comida Trabajo (not 'Supermercado').
    for words, candidates in _CATEGORY_HINTS:
        if any(re.search(rf"\b{re.escape(word)}\b", desc_norm) for word in words):
            for candidate in candidates:
                if candidate.lower() in by_lower:
                    return by_lower[candidate.lower()]
    for cat in categories:
        cat_norm = _strip_accents(cat.lower())
        if cat_norm and re.search(rf"\b{re.escape(cat_norm)}\b", desc_norm):
            return cat
    return ""


def _strip_account_alias(desc: str, alias: str) -> str:
    if not alias:
        return desc
    cleaned = re.sub(rf"(?i)\b{re.escape(alias)}\b", " ", desc)
    return re.sub(r"\s+", " ", cleaned).strip()


def _strip_parser_noise(segment: str, amount_match: re.Match[str]) -> str:
    before = segment[: amount_match.start()].strip()
    after = segment[amount_match.end() :].strip()
    desc = f"{before} {after}".strip()
    desc = _DATE_WORDS_RE.sub(" ", desc)
    desc = _DATE_SLASH_RE.sub(" ", desc)
    desc = _INSTALLMENTS_NOISE_RE.sub(" ", desc)
    return re.sub(r"\s+", " ", desc).strip()


def _split_candidate_segments(text: str) -> list[str]:
    parts = [p.strip() for p in _CONNECTOR_RE.split(text) if p.strip()]
    if len(parts) <= 1:
        return [text.strip()]
    if all(_AMOUNT_TOKEN_RE.search(part) for part in parts):
        return parts
    return [text.strip()]


def _amount_matches(segment: str) -> list[re.Match[str]]:
    installment_spans = [m.span() for m in _INSTALLMENTS_NOISE_RE.finditer(segment)]
    matches: list[re.Match[str]] = []
    for match in _AMOUNT_TOKEN_RE.finditer(segment):
        start, end = match.span()
        if any(start >= s and end <= e for s, e in installment_spans):
            continue
        matches.append(match)
    return matches


def try_rule_parse_one(
    segment: str,
    *,
    today: date,
    categories: list[str],
    account_aliases: list[str],
    default_currency: str,
) -> ParsedExpense | None:
    matches = _amount_matches(segment)
    if len(matches) != 1:
        return None
    m = matches[0]
    multiplier = (m.group("multiplier") or "").lower()
    value = _decimal_from_locale(m.group("number"), has_multiplier=bool(multiplier))
    if value is None:
        return None
    value *= _MULTIPLIERS.get(multiplier, Decimal("1"))
    if value <= 0:
        return None

    currency_raw = m.group("currency_before") or m.group("currency_after") or ""
    currency = _canonical_currency(currency_raw, default_currency)
    desc_raw = _strip_parser_noise(segment, m)
    if not desc_raw:
        return None

    date_segment = _INSTALLMENTS_NOISE_RE.sub(" ", segment)
    date_str, warnings, date_needs_confirmation = _resolve_relative_date(date_segment, today)
    sign = m.group("sign") or ""
    desc_norm = _strip_accents(desc_raw.lower())
    segment_norm = _strip_accents(segment.lower())

    account = _find_account_alias(segment, account_aliases) or "MP"
    account_dest = ""
    tx_type = "gasto"
    confidence = 0.92
    needs_confirmation = date_needs_confirmation

    if sign == "+":
        tx_type = "ingreso"
    elif sign == "-":
        tx_type = "gasto"
    elif _INCOME_RE.search(segment_norm):
        tx_type = "ingreso"
    elif _EXPENSE_RE.search(segment_norm):
        tx_type = "gasto"

    if _TRANSFER_RE.search(segment_norm):
        transfer_match = _TRANSFER_BETWEEN_RE.search(segment)
        if transfer_match:
            src = _find_account_alias(transfer_match.group(1), account_aliases)
            dst = _find_account_alias(transfer_match.group(2), account_aliases)
            if src and dst and src != dst:
                account = src
                account_dest = dst
                tx_type = "transferencia"
                confidence = 0.95
            else:
                warnings.append("Transferencia ambigua; se registra como gasto/ingreso.")
                needs_confirmation = True
                confidence = 0.74
        elif any(k in segment_norm for k in ("retiro", "extraccion", "saque")):
            cash = _find_account_alias("Efectivo", account_aliases)
            if account and cash and account != cash:
                account_dest = cash
                tx_type = "transferencia"
            else:
                needs_confirmation = True
        elif "deposit" in segment_norm:
            cash = _find_account_alias("Efectivo", account_aliases)
            if account and cash and account != cash:
                account_dest = account
                account = cash
                tx_type = "transferencia"
            else:
                needs_confirmation = True
        else:
            warnings.append("Transferencia a persona externa o incompleta.")
            needs_confirmation = True
            confidence = min(confidence, 0.78)

    inst_current = 0
    inst_total = 0
    inst = detect_installments(segment)
    if inst is not None:
        inst_current, inst_total = inst
        if inst_current > 0:
            warnings.append(f"Cuota {inst_current}/{inst_total} detectada; confirmar.")
        else:
            warnings.append(
                f"Compra en {inst_total} cuotas detectada; podes guardar total hoy o generar cuotas."
            )
        needs_confirmation = True
        confidence = min(confidence, 0.82)

    if account:
        desc_raw = _strip_account_alias(desc_raw, account)
    description = _title_description(desc_raw)
    category = canonical_category(f"{description} {desc_norm}", categories)

    amount_cents = decimal_to_cents(value)
    if tx_type == "transferencia":
        signed_cents = amount_cents
    else:
        signed_cents = amount_cents if tx_type == "ingreso" else -amount_cents

    return ParsedExpense(
        amount_cents=signed_cents,
        description=description,
        category=category,
        date=date_str,
        account=account,
        account_dest=account_dest,
        tx_type=tx_type,
        currency=currency,
        confidence=confidence,
        needs_confirmation=needs_confirmation,
        warnings=warnings,
        installment_current=inst_current,
        installment_total=inst_total,
    )


def try_rule_parse_segments(
    text: str,
    *,
    today: date,
    categories: list[str],
    account_aliases: list[str],
    default_currency: str,
) -> list[ParsedExpense]:
    segments = _split_candidate_segments(text)
    parsed: list[ParsedExpense] = []
    for segment in segments:
        item = try_rule_parse_one(
            segment,
            today=today,
            categories=categories,
            account_aliases=account_aliases,
            default_currency=default_currency,
        )
        if item is None:
            return []
        parsed.append(item)
    return parsed
