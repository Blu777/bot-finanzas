"""Async hybrid transaction categorizer: rules -> Firefly/cache history -> grounded Gemini batch."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError
from mp_bot.clients.gemini import GeminiClient
from mp_bot.domain.money import cents_to_api_amount, decimal_to_cents, normalize_description
from mp_bot.parser.mp_classifier import classify_mp_movement
from mp_bot.parser.rules import canonical_category
from mp_bot.storage.ledger import Ledger

log = logging.getLogger(__name__)
_MAX_CONCURRENCY = 8
_AI_BATCH_SIZE = 20
_AI_BATCH_CONCURRENCY = 2
_HISTORY_LOOKBACK_DAYS = 180
_INCOME_ONLY_CATEGORIES = frozenset({"ingreso", "ingresos", "sueldo", "salario"})


@dataclass
class GeminiResult:
    deterministic: int = 0
    from_history: int = 0
    classified: int = 0
    unknown: int = 0
    errors: int = 0
    details: list[str] = field(default_factory=list)
    proposed_new: list[str] = field(default_factory=list)
    review_items: list[dict[str, Any]] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"Categorizadas por reglas: {self.deterministic}",
        ]
        if self.from_history:
            lines.append(f"Categorizadas por historial: {self.from_history}")
        lines.extend(
            [
                f"Categorizadas por IA:     {self.classified}",
                f"Sin categoria (UNKNOWN):  {self.unknown}",
                f"Errores:                  {self.errors}",
            ]
        )
        if self.proposed_new:
            lines.append(
                f"Categorias nuevas propuestas (no creadas): {', '.join(self.proposed_new)}"
            )
        if self.details:
            lines.append("")
            lines.append("Detalle:")
            lines.extend(f"- {d}" for d in self.details[:8])
            if len(self.details) > 8:
                lines.append(f"... y {len(self.details) - 8} mas")
        return "\n".join(lines)


def _signed_amount_cents(j: dict[str, Any]) -> int:
    try:
        dec = abs(Decimal(str(j.get("amount") or "0")))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    cents = decimal_to_cents(dec)
    return -cents if (j.get("type") or "").strip().lower() == "withdrawal" else cents


def _format_tx_for_prompt(t: dict[str, Any]) -> dict[str, Any]:
    j = t["attributes"]["transactions"][0]
    full_desc = (j.get("description") or "").strip()
    desc = full_desc[:80]
    date_raw = (j.get("date") or "")[:10]
    signed_cents = _signed_amount_cents(j)
    return {
        "id": str(t["id"]),
        "description": desc,
        "full_description": full_desc,
        "signed_cents": signed_cents,
        "date": date_raw,
        "amount": cents_to_api_amount(signed_cents),
    }


async def _apply_metadata(
    client: AsyncFireflyClient,
    group_id: str,
    *,
    category_name: str | None = None,
    add_tags: tuple[str, ...] = (),
) -> None:
    meta_fn = getattr(client, "update_transaction_metadata", None)
    if callable(meta_fn):
        await meta_fn(group_id, category_name=category_name, add_tags=add_tags)
        return
    if category_name:
        await client.update_transaction_category(group_id, category_name)
    for tag in add_tags:
        await client.add_tag(group_id, tag)


async def _load_firefly_history_map(
    client: AsyncFireflyClient,
    cats_map: dict[str, str],
    *,
    lookback_days: int = _HISTORY_LOOKBACK_DAYS,
) -> dict[tuple[str, int], str]:
    """Build (normalized_description, sign) -> category map from recent Firefly history.

    Prefers manually categorized transactions (without 'ai-classified') over AI-classified ones,
    and more recent transactions over older ones.
    """
    list_fn = getattr(client, "list_transactions", None)
    if not callable(list_fn):
        return {}
    today = date.today()
    start = (today - timedelta(days=lookback_days)).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    try:
        items = await list_fn(start, end)
    except FireflyError as exc:
        log.warning("No se pudo cargar historial de Firefly para categorizacion: %s", exc)
        return {}
    except Exception as exc:
        log.warning("Error inesperado cargando historial de Firefly: %s", exc)
        return {}

    # Track (is_manual, date_str, category_name) per key
    best: dict[tuple[str, int], tuple[bool, str, str]] = {}
    for item in items:
        for j in item.get("attributes", {}).get("transactions", []):
            cat_raw = str(j.get("category_name") or "").strip()
            if not cat_raw or cat_raw.lower() not in cats_map:
                continue
            tags = {str(t).strip().lower() for t in (j.get("tags") or [])}
            if "ai-miss" in tags:
                continue
            desc = str(j.get("description") or "").strip()
            norm = normalize_description(desc)
            if not norm:
                continue
            signed_cents = _signed_amount_cents(j)
            sign = 1 if signed_cents >= 0 else -1
            canonical = cats_map[cat_raw.lower()]
            if sign < 0 and canonical.lower() in _INCOME_ONLY_CATEGORIES:
                continue
            is_manual = "ai-classified" not in tags
            tx_date = str(j.get("date") or "")[:10]
            key = (norm, sign)
            prev = best.get(key)
            if prev is None or (is_manual, tx_date) > (prev[0], prev[1]):
                best[key] = (is_manual, tx_date, canonical)
    return {k: v[2] for k, v in best.items()}


def _sanitize_ai_category(
    cat_name: str,
    signed_cents: int,
    cats_map: dict[str, str],
) -> str:
    """Apply direction and canonical-name guardrails to AI predictions."""
    cleaned = (cat_name or "").strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if signed_cents < 0 and lower in _INCOME_ONLY_CATEGORIES:
        return ""
    if lower == "subscripciones" and "suscripciones" in cats_map:
        return cats_map["suscripciones"]
    return cleaned


async def categorize_pending_async(
    client: AsyncFireflyClient,
    gemini: GeminiClient,
    *,
    tag_filter: str = "mercadopago",
    ledger: Ledger | None = None,
) -> GeminiResult:
    res = GeminiResult()
    escaped_tag = (tag_filter or "mercadopago").replace("\\", "\\\\").replace('"', '\\"')
    query = f'tag_is:"{escaped_tag}" has_no_category:true -tag_is:"ai-miss"'
    txs_raw = await client.search_transactions(query, limit=200)
    if not txs_raw:
        return res

    txs = [_format_tx_for_prompt(t) for t in txs_raw]
    cats = [c["attributes"]["name"] for c in await client.list_categories()]
    cats_map = {c.lower(): c for c in cats}

    det_matches: list[tuple[dict[str, Any], str, bool]] = []
    ai_txs: list[dict[str, Any]] = []
    for tx in txs:
        cls = classify_mp_movement(tx["full_description"], tx["signed_cents"])
        if cls.matched_rule and cls.categoria:
            if cls.categoria.lower() not in cats_map:
                await client.get_or_create_category(cls.categoria)
                cats.append(cls.categoria)
                cats_map[cls.categoria.lower()] = cls.categoria
            det_matches.append((tx, cats_map[cls.categoria.lower()], cls.es_gasto_operativo))
            continue

        rule_cat = canonical_category(tx["full_description"], cats)
        if rule_cat and rule_cat.lower() in cats_map:
            det_matches.append((tx, cats_map[rule_cat.lower()], True))
        else:
            ai_txs.append(tx)

    sem = asyncio.Semaphore(_MAX_CONCURRENCY)

    async def _apply_det(tx: dict[str, Any], cat_name: str, is_op: bool) -> None:
        async with sem:
            try:
                tags = ("rule-classified",) if is_op else ("rule-classified", "no-operativo")
                await _apply_metadata(client, tx["id"], category_name=cat_name, add_tags=tags)
                if ledger is not None:
                    await asyncio.to_thread(ledger.update_category_by_firefly_id, tx["id"], cat_name)
                res.deterministic += 1
            except Exception as exc:
                res.errors += 1
                res.details.append(f"err regla #{tx['id']}: {exc}")

    if det_matches:
        await asyncio.gather(*(_apply_det(tx, cat, op) for tx, cat, op in det_matches))

    if not ai_txs:
        return res

    if not cats:
        res.errors += len(ai_txs)
        res.details.append("No hay categorias en Firefly. Crear primero.")
        return res

    # Deduplicate by (normalized_description, sign) to avoid paying tokens for repeated merchants
    grouped: dict[tuple[str, int], list[dict[str, Any]]] = {}
    unique_reps: list[dict[str, Any]] = []
    unique_keys: list[tuple[str, int]] = []
    for tx in ai_txs:
        key = (
            normalize_description(tx["full_description"]) or tx["id"],
            1 if tx["signed_cents"] >= 0 else -1,
        )
        if key not in grouped:
            grouped[key] = []
            unique_reps.append(tx)
            unique_keys.append(key)
        grouped[key].append(tx)

    # 1. Check local SQLite merchant_cache first (0 ms, avoids fetching 180d Firefly history when cached)
    history_matches: list[tuple[dict[str, Any], str]] = []
    cache_miss_keys: list[tuple[str, int]] = []
    cache_miss_reps: list[dict[str, Any]] = []
    for key, rep in zip(unique_keys, unique_reps, strict=True):
        norm_desc, sign = key
        cached_cat: str | None = None
        if ledger is not None:
            cached = await asyncio.to_thread(
                ledger.get_cached_merchant_category, norm_desc, sign
            )
            if cached and cached.lower() in cats_map:
                cached_cat = cats_map[cached.lower()]
        if cached_cat:
            for tx in grouped[key]:
                history_matches.append((tx, cached_cat))
        else:
            cache_miss_keys.append(key)
            cache_miss_reps.append(rep)

    # 2. Only fetch Firefly 180-day history if there are still uncached merchants
    remaining_keys: list[tuple[str, int]] = []
    remaining_reps: list[dict[str, Any]] = []
    if cache_miss_keys:
        history_map = await _load_firefly_history_map(client, cats_map)
        for key, rep in zip(cache_miss_keys, cache_miss_reps, strict=True):
            norm_desc, sign = key
            matched_cat = history_map.get(key)
            if matched_cat:
                if ledger is not None:
                    await asyncio.to_thread(
                        ledger.set_cached_merchant_category,
                        norm_desc,
                        sign,
                        matched_cat,
                        source="firefly_history",
                    )
                for tx in grouped[key]:
                    history_matches.append((tx, matched_cat))
            else:
                remaining_keys.append(key)
                remaining_reps.append(rep)

    async def _apply_history(tx: dict[str, Any], cat_name: str) -> None:
        async with sem:
            try:
                await _apply_metadata(
                    client, tx["id"], category_name=cat_name, add_tags=("history-classified",)
                )
                if ledger is not None:
                    await asyncio.to_thread(ledger.update_category_by_firefly_id, tx["id"], cat_name)
                res.from_history += 1
            except Exception as exc:
                res.errors += 1
                res.details.append(f"err historial #{tx['id']}: {exc}")

    if history_matches:
        await asyncio.gather(*(_apply_history(tx, cat) for tx, cat in history_matches))

    if not remaining_reps:
        return res

    ai_sem = asyncio.Semaphore(_AI_BATCH_CONCURRENCY)
    predictions_by_key: dict[tuple[str, int], str] = {}
    failed_keys: set[tuple[str, int]] = set()

    async def _run_chunk(chunk_keys: list[tuple[str, int]], chunk_reps: list[dict[str, Any]]) -> None:
        async with ai_sem:
            try:
                predicted = await gemini.categorize_batch(chunk_reps, cats)
            except Exception as exc:
                log.exception("Gemini categorize_batch fallo para chunk de %d txs", len(chunk_reps))
                failed_keys.update(chunk_keys)
                res.details.append(f"Gemini error: {exc}")
                return
            if len(predicted) != len(chunk_reps):
                failed_keys.update(chunk_keys)
                res.details.append(
                    f"respuesta IA invalida (len={len(predicted)}, expected={len(chunk_reps)})"
                )
                return
            for key, rep, cat_name in zip(chunk_keys, chunk_reps, predicted, strict=True):
                predictions_by_key[key] = _sanitize_ai_category(
                    cat_name, rep["signed_cents"], cats_map
                )

    chunks = [
        (remaining_keys[i : i + _AI_BATCH_SIZE], remaining_reps[i : i + _AI_BATCH_SIZE])
        for i in range(0, len(remaining_reps), _AI_BATCH_SIZE)
    ]
    await asyncio.gather(*(_run_chunk(ck, cr) for ck, cr in chunks))

    for key in failed_keys:
        res.errors += len(grouped[key])

    to_apply: list[tuple[tuple[str, int], dict[str, Any], str]] = []
    cached_keys: set[tuple[str, int]] = set()
    for key, cat_name in predictions_by_key.items():
        group_txs = grouped[key]
        rep = group_txs[0]
        is_known_cat = bool(cat_name and cat_name.lower() in cats_map)
        canonical_for_review = cats_map[cat_name.lower()] if is_known_cat else ""
        res.review_items.append(
            {
                "group_ids": [t["id"] for t in group_txs],
                "description": rep["description"],
                "full_description": rep["full_description"],
                "norm_key": key[0],
                "sign": key[1],
                "date": rep["date"],
                "amount": rep["amount"],
                "signed_cents": rep["signed_cents"],
                "category": canonical_for_review,
                "proposed_new": "" if is_known_cat else cat_name,
                "status": "ai" if is_known_cat else "unknown",
            }
        )
        if is_known_cat and ledger is not None and key not in cached_keys:
            cached_keys.add(key)
            await asyncio.to_thread(
                ledger.set_cached_merchant_category,
                key[0],
                key[1],
                canonical_for_review,
                source="ai",
            )
        for tx in group_txs:
            to_apply.append((key, tx, cat_name))

    async def _apply_ai(tx: dict[str, Any], cat_name: str) -> None:
        async with sem:
            tid = tx["id"]
            short_desc = tx["description"][:50]
            try:
                if not cat_name or cat_name.lower() not in cats_map:
                    await _apply_metadata(client, tid, add_tags=("ai-miss",))
                    res.unknown += 1
                    if cat_name:
                        res.details.append(f"NUEVA (sin confirmar): {short_desc} -> {cat_name}")
                        if cat_name not in res.proposed_new:
                            res.proposed_new.append(cat_name)
                    else:
                        res.details.append(f"UNKNOWN: {short_desc}")
                    return

                canonical = cats_map[cat_name.lower()]
                await _apply_metadata(
                    client, tid, category_name=canonical, add_tags=("ai-classified",)
                )
                if ledger is not None:
                    await asyncio.to_thread(ledger.update_category_by_firefly_id, tid, canonical)
                res.classified += 1
            except Exception as exc:
                res.errors += 1
                res.details.append(f"err #{tid}: {exc}")

    if to_apply:
        await asyncio.gather(*(_apply_ai(tx, pred) for _, tx, pred in to_apply))
    # Prioritize unknown items first in review_items
    res.review_items.sort(key=lambda item: (0 if item["status"] == "unknown" else 1, item["date"]))
    return res
