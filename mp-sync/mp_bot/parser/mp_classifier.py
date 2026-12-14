"""Deterministic Mercado Pago movement classifier with optional external JSON overrides.

Evaluation order:
1. Non-operative flows (es_gasto_operativo = False): broker investments, MP reserves,
   transfers between own accounts, MP yields, MEP dollar sales.
2. Deterministic merchant/contact rules (built-in + optional external JSON file).
3. P2P transfer fallbacks (outflow / inflow).
4. Unmatched (matched_rule = '') for general/AI classification.
"""
from __future__ import annotations

import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MPClassification:
    tipo_flujo: str
    categoria: str
    etiqueta_normalizada: str
    es_gasto_operativo: bool
    matched_rule: str = ""


# Generic AR merchant rules (personal/contact rules can be added via MP_RULES_FILE JSON)
_GENERIC_DETERMINISTIC_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("sala de ensayo", "clases bajo", "clase bajo", "cuerdas bajo"), "Bajo", "Bajo / Sala de ensayo"),
    (("prestamo", "creditos de mercado pago", "pago de cuota"), "Prestamos", "Préstamo / Cuota"),
    (("rappi", "pedidosya", "pedidos ya"), "Delivery", "Delivery"),
    (("farmacity",), "Farmacia", "Farmacia (Farmacity)"),
    (
        ("supermercado", "carrefour", "coto", "disco", "jumbo", "vea", "changomas", "chango mas"),
        "Supermercado",
        "Supermercado",
    ),
    (
        ("sube", "emova subte", "subte", "uber", "cabify", "didi", "dlocal argentina sa"),
        "Transporte",
        "Transporte",
    ),
    (("tuenti",), "Servicios", "Telefonía móvil (Tuenti)"),
)

_CUSTOM_DETERMINISTIC_RULES: list[tuple[tuple[str, ...], str, str]] = []
_CUSTOM_OWN_ACCOUNT_PATTERNS: list[str] = []

_P2P_OUTFLOW_PREFIX_RE = re.compile(r"^\s*transferencia\s+enviada\s+", re.IGNORECASE)
_P2P_INFLOW_PREFIX_RE = re.compile(r"^\s*transferencia\s+recibida\s+", re.IGNORECASE)
_RENDIMIENTO_RE = re.compile(r"\brendimientos?\b", re.IGNORECASE)


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn"
    )


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", _strip_accents(value or "").casefold()).strip()


def _contains_any(norm_text: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return any(
        bool(re.search(rf"(?<!\w){re.escape(p)}(?!\w)", norm_text))
        for p in patterns
        if p
    )


def load_custom_rules(rules_path: str | Path | None) -> int:
    """Load optional custom rules and own-account patterns from a JSON file.

    Expected JSON structure:
    {
      "own_account_patterns": ["nombre apellido"],
      "rules": [
        {"patterns": ["comercio"], "category": "Alimentos", "label": "Comercio X"}
      ]
    }
    """
    _CUSTOM_DETERMINISTIC_RULES.clear()
    _CUSTOM_OWN_ACCOUNT_PATTERNS.clear()
    if not rules_path:
        return 0
    path = Path(rules_path)
    if not path.exists():
        log.warning("MP_RULES_FILE no encontrado: %s", path)
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    for pat in data.get("own_account_patterns", []):
        norm_pat = _norm(str(pat))
        if norm_pat:
            _CUSTOM_OWN_ACCOUNT_PATTERNS.append(norm_pat)
    for item in data.get("rules", []):
        patterns = tuple(_norm(str(p)) for p in item.get("patterns", []) if str(p).strip())
        cat = str(item.get("category") or "").strip()
        label = str(item.get("label") or "").strip()
        if patterns and cat:
            _CUSTOM_DETERMINISTIC_RULES.append((patterns, cat, label or cat))
    log.info(
        "Cargadas %d reglas MP personalizadas y %d patrones de cuenta propia desde %s",
        len(_CUSTOM_DETERMINISTIC_RULES),
        len(_CUSTOM_OWN_ACCOUNT_PATTERNS),
        path,
    )
    return len(_CUSTOM_DETERMINISTIC_RULES)


def _resolve_is_outflow(amount_cents: int, direccion: str, norm_desc: str) -> bool:
    dir_norm = (direccion or "").strip().lower()
    if dir_norm in {"outflow", "egreso", "salida", "gasto"}:
        return True
    if dir_norm in {"inflow", "ingreso", "entrada"}:
        return False
    if amount_cents < 0:
        return True
    if amount_cents > 0:
        return False
    return not _P2P_INFLOW_PREFIX_RE.search(norm_desc)


def classify_mp_movement(
    description: str,
    amount_cents: int = 0,
    *,
    direccion: str = "",
    extra_rules: tuple[tuple[tuple[str, ...], str, str], ...] = (),
    own_account_patterns: tuple[str, ...] = (),
) -> MPClassification:
    """Classify a Mercado Pago movement deterministically before falling back to AI."""
    raw_desc = (description or "").strip()
    norm_desc = _norm(raw_desc)
    is_outflow = _resolve_is_outflow(amount_cents, direccion, norm_desc)

    # 1. Non-operative flows
    if _contains_any(norm_desc, ("bull market brokers sa", "bull market brokers")):
        return MPClassification(
            tipo_flujo="inversion",
            categoria="Inversiones",
            etiqueta_normalizada="Fondeo broker de inversión (Bull Market Brokers)",
            es_gasto_operativo=False,
            matched_rule="non_operative:inversion",
        )

    if "dinero reservado" in norm_desc:
        label = (
            "Reserva de dinero (Dinero reservado Pc)"
            if "dinero reservado pc" in norm_desc
            else "Reserva de dinero"
        )
        return MPClassification(
            tipo_flujo="movimiento_reserva",
            categoria="Movimientos Internos",
            etiqueta_normalizada=label,
            es_gasto_operativo=False,
            matched_rule="non_operative:movimiento_reserva",
        )

    if "dinero retirado" in norm_desc:
        label = (
            "Liberación de reserva (Dinero retirado Pc)"
            if "dinero retirado pc" in norm_desc
            else "Liberación de reserva"
        )
        return MPClassification(
            tipo_flujo="movimiento_reserva",
            categoria="Movimientos Internos",
            etiqueta_normalizada=label,
            es_gasto_operativo=False,
            matched_rule="non_operative:movimiento_reserva",
        )

    norm_own_param = [_norm(p) for p in own_account_patterns if p and p.strip()]
    all_own_patterns = [*norm_own_param, *_CUSTOM_OWN_ACCOUNT_PATTERNS]
    if all_own_patterns and _contains_any(norm_desc, all_own_patterns):
        label = (
            "Transferencia a cuenta propia"
            if is_outflow
            else "Transferencia desde cuenta propia"
        )
        return MPClassification(
            tipo_flujo="transferencia_propia",
            categoria="Movimientos Internos",
            etiqueta_normalizada=label,
            es_gasto_operativo=False,
            matched_rule="non_operative:transferencia_propia",
        )

    if _RENDIMIENTO_RE.search(norm_desc):
        return MPClassification(
            tipo_flujo="ingreso_rendimientos",
            categoria="Inversiones",
            etiqueta_normalizada="Rendimientos Mercado Pago",
            es_gasto_operativo=False,
            matched_rule="non_operative:ingreso_rendimientos",
        )

    if "venta de dolar mep" in norm_desc:
        return MPClassification(
            tipo_flujo="ingreso_inversion",
            categoria="Inversiones",
            etiqueta_normalizada="Venta de Dólar MEP",
            es_gasto_operativo=False,
            matched_rule="non_operative:ingreso_inversion",
        )

    norm_extra_rules = tuple(
        (tuple(_norm(p) for p in pats if p and p.strip()), cat, label)
        for pats, cat, label in extra_rules
    )
    # 2. Deterministic merchant/contact rules (custom overrides first, then generic)
    for patterns, categoria, etiqueta in (
        *norm_extra_rules,
        *_CUSTOM_DETERMINISTIC_RULES,
        *_GENERIC_DETERMINISTIC_RULES,
    ):
        if _contains_any(norm_desc, patterns):
            if is_outflow:
                return MPClassification(
                    tipo_flujo="gasto_consumo",
                    categoria=categoria,
                    etiqueta_normalizada=etiqueta,
                    es_gasto_operativo=True,
                    matched_rule=f"deterministic:{patterns[0]}",
                )
            return MPClassification(
                tipo_flujo="ingreso_terceros",
                categoria=categoria,
                etiqueta_normalizada=etiqueta,
                es_gasto_operativo=False,
                matched_rule=f"deterministic:{patterns[0]}",
            )

    # 3. Fallback for unmapped P2P transfers
    is_p2p = (
        _P2P_OUTFLOW_PREFIX_RE.search(norm_desc)
        or _P2P_INFLOW_PREFIX_RE.search(norm_desc)
        or norm_desc == "transferencia"
        or norm_desc.startswith("transferencia ")
    )
    if is_p2p:
        if is_outflow:
            counterparty = _P2P_OUTFLOW_PREFIX_RE.sub("", raw_desc).strip()
            etiqueta = (
                f"Transferencia a conocido / tercero ({counterparty})"
                if counterparty
                else "Transferencia enviada a terceros"
            )
            return MPClassification(
                tipo_flujo="transferencia_terceros",
                categoria="Transferencias",
                etiqueta_normalizada=etiqueta,
                es_gasto_operativo=True,
                matched_rule="fallback:p2p_outflow",
            )
        return MPClassification(
            tipo_flujo="ingreso_terceros",
            categoria="Ingreso",
            etiqueta_normalizada="Transferencia recibida de terceros",
            es_gasto_operativo=False,
            matched_rule="fallback:p2p_inflow",
        )

    # 4. Unmatched -> delegate to AI/general classifier
    return MPClassification(
        tipo_flujo="gasto_consumo" if is_outflow else "ingreso_terceros",
        categoria="",
        etiqueta_normalizada=raw_desc or "Mercado Pago",
        es_gasto_operativo=is_outflow,
        matched_rule="",
    )


def map_tipo_flujo_to_tx_type(tipo_flujo: str, amount_cents: int) -> str:
    if tipo_flujo in {"movimiento_reserva", "transferencia_propia"}:
        return "transferencia"
    if tipo_flujo in {"ingreso_rendimientos", "ingreso_inversion", "ingreso_terceros"}:
        return "ingreso"
    if tipo_flujo in {"gasto_consumo", "transferencia_terceros", "inversion"}:
        return "gasto" if amount_cents <= 0 else "ingreso"
    return "gasto" if amount_cents < 0 else "ingreso"
