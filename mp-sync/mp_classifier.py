"""Clasificador deterministico y reglas de negocio para resumenes de Mercado Pago.

Orden de evaluacion:
1. Flujos no operativos (es_gasto_operativo = False): inversiones, reservas,
   transferencias entre cuentas propias, rendimientos, venta de dolar MEP.
2. Reglas deterministicas por substring case-insensitive (comercios y contactos).
3. Fallback para transferencias P2P no mapeadas (salidas / entradas).
4. Sin match (matched_rule = "") para delegar al clasificador general (IA / fallback).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class MPClassification:
    tipo_flujo: str
    categoria: str
    etiqueta_normalizada: str
    es_gasto_operativo: bool
    matched_rule: str = ""


# Reglas deterministicas (match por substring case-insensitive / accent-insensitive)
# Cada tupla: (patterns, categoria, etiqueta_normalizada)
_DETERMINISTIC_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("pulvirenti tina",), "Vivienda", "Alquiler (Pulvirenti Tina)"),
    (("pablo hugo rinaldi",), "Música", "Luthier (Pablo Hugo Rinaldi)"),
    (
        ("hector emilio velandia mendoza",),
        "Música",
        "Clases de bajo (Héctor Emilio Velandia Mendoza)",
    ),
    (
        ("pablo gabriel goldberg",),
        "Entrenamiento y Deporte",
        "Gimnasio (Pablo Gabriel Goldberg)",
    ),
    (
        ("el mirador padel",),
        "Entrenamiento y Deporte",
        "Pádel (El Mirador Padel)",
    ),
    (
        ("ruizyroca",),
        "Perfumería y Cuidado Personal",
        "Perfumería Ruiz Roca",
    ),
    (("farmacity",), "Salud y Farmacia", "Farmacia (Farmacity)"),
    (
        ("paloma",),
        "Alimentos y Almacén",
        "Almacén / Chino del barrio (Paloma)",
    ),
    (
        ("mv pasteleria",),
        "Alimentos y Gastronomía",
        "Pastelería (MV Pastelería)",
    ),
    (
        ("rincon natural",),
        "Alimentos y Almacén",
        "Dietética / Almacén natural (Rincón Natural)",
    ),
    (("supermercado", "carrefour"), "Alimentos y Almacén", "Supermercado"),
    (
        ("dall italia", "portico heladeria"),
        "Alimentos y Gastronomía",
        "Gastronomía / Heladería",
    ),
    (
        ("sube", "emova subte"),
        "Transporte",
        "Transporte público (SUBE / Subte)",
    ),
    (("tuenti",), "Servicios y Suscripciones", "Telefonía móvil (Tuenti)"),
    (
        ("dlocal argentina sa",),
        "Servicios y Suscripciones",
        "Servicio / suscripción digital (dLocal)",
    ),
    (
        ("ns-medrano",),
        "Comercios y Varios",
        "Comercio QR a confirmar (NS-MEDRANO)",
    ),
)

_OWN_ACCOUNT_PATTERNS: tuple[str, ...] = (
    "tiago natale",
    "natale tiago",
    "tiago, natale",
    "natale, tiago",
)

_P2P_OUTFLOW_PREFIX_RE = re.compile(r"^\s*transferencia\s+enviada\s+", re.IGNORECASE)
_P2P_INFLOW_PREFIX_RE = re.compile(r"^\s*transferencia\s+recibida\s+", re.IGNORECASE)
_RENDIMIENTO_RE = re.compile(r"\brendimientos?\b", re.IGNORECASE)


def _strip_accents(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFD", value) if unicodedata.category(c) != "Mn"
    )


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", _strip_accents(value or "").casefold()).strip()


def _contains_any(norm_text: str, patterns: tuple[str, ...]) -> bool:
    return any(p in norm_text for p in patterns)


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
    if _P2P_INFLOW_PREFIX_RE.search(norm_desc):
        return False
    return True


def classify_mp_movement(
    description: str,
    amount_cents: int = 0,
    *,
    direccion: str = "",
) -> MPClassification:
    """Aplica las reglas de negocio sobre una descripcion de Mercado Pago.

    Si ninguna regla deterministica ni fallback P2P aplica, devuelve
    ``matched_rule=""`` y ``categoria=""`` para que el clasificador general
    (por ejemplo Gemini o el fallback de categoria) resuelva el movimiento.
    """
    raw_desc = (description or "").strip()
    norm_desc = _norm(raw_desc)
    is_outflow = _resolve_is_outflow(amount_cents, direccion, norm_desc)

    # 1. Flujos no operativos (es_gasto_operativo = False)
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
            categoria="Reserva / Cuenta Propia",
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
            categoria="Reserva / Cuenta Propia",
            etiqueta_normalizada=label,
            es_gasto_operativo=False,
            matched_rule="non_operative:movimiento_reserva",
        )

    if _contains_any(norm_desc, _OWN_ACCOUNT_PATTERNS):
        label = (
            "Transferencia a cuenta propia"
            if is_outflow
            else "Transferencia desde cuenta propia"
        )
        return MPClassification(
            tipo_flujo="transferencia_propia",
            categoria="Reserva / Cuenta Propia",
            etiqueta_normalizada=label,
            es_gasto_operativo=False,
            matched_rule="non_operative:transferencia_propia",
        )

    if _RENDIMIENTO_RE.search(norm_desc):
        return MPClassification(
            tipo_flujo="ingreso_rendimientos",
            categoria="Rendimientos",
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

    # 2. Reglas deterministicas por substring case-insensitive
    for patterns, categoria, etiqueta in _DETERMINISTIC_RULES:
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

    # 3. Fallback para transferencias P2P no mapeadas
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
                categoria="Transferencias a Terceros",
                etiqueta_normalizada=etiqueta,
                es_gasto_operativo=True,
                matched_rule="fallback:p2p_outflow",
            )
        return MPClassification(
            tipo_flujo="ingreso_terceros",
            categoria="Ingresos / Reembolsos",
            etiqueta_normalizada="Transferencia recibida de terceros",
            es_gasto_operativo=False,
            matched_rule="fallback:p2p_inflow",
        )

    # 4. Sin match deterministico: delegar al clasificador general
    return MPClassification(
        tipo_flujo="gasto_consumo" if is_outflow else "ingreso_terceros",
        categoria="",
        etiqueta_normalizada=raw_desc or "Mercado Pago",
        es_gasto_operativo=is_outflow,
        matched_rule="",
    )


def map_tipo_flujo_to_tx_type(tipo_flujo: str, amount_cents: int) -> str:
    """Convierte tipo_flujo de negocio al tx_type mecanico del ledger/Firefly."""
    if tipo_flujo in {"movimiento_reserva", "transferencia_propia"}:
        return "transferencia"
    if tipo_flujo in {"ingreso_rendimientos", "ingreso_inversion", "ingreso_terceros"}:
        return "ingreso"
    if tipo_flujo in {"gasto_consumo", "transferencia_terceros", "inversion"}:
        return "gasto" if amount_cents <= 0 else "ingreso"
    return "gasto" if amount_cents < 0 else "ingreso"
