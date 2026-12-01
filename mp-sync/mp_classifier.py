"""Backward-compatible shim for mp_bot.parser.mp_classifier."""
from mp_bot.parser.mp_classifier import (
    MPClassification,
    classify_mp_movement,
    load_custom_rules,
    map_tipo_flujo_to_tx_type,
)

__all__ = [
    "MPClassification",
    "classify_mp_movement",
    "load_custom_rules",
    "map_tipo_flujo_to_tx_type",
]
