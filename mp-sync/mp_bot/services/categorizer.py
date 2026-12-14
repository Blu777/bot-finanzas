"""Async hybrid transaction categorizer: deterministic rules first, chunked/deduped Gemini batch second."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from mp_bot.clients.firefly import AsyncFireflyClient
from mp_bot.clients.gemini import GeminiClient
from mp_bot.domain.money import cents_to_api_amount, decimal_to_cents, normalize_description
from mp_bot.parser.mp_classifier import classify_mp_movement
from mp_bot.parser.rules import canonical_category

log = logging.getLogger(__name__)
_MAX_CONCURRENCY = 8
_AI_BATCH_SIZE = 30
_AI_BATCH_CONCURRENCY = 2


@dataclass
class GeminiResult:
    deterministic: int = 0
    classified: int = 0
    unknown: int = 0
    errors: int = 0
    details: list[str] = field(default_factory=list)
    proposed_new: list[str] = field(default_factory=list)

    def summary(self) -> str:
        lines = [
            f"Categorizadas por reglas: {self.deterministic}",
            f"Categorizadas por IA:     {self.classified}",
            f"Sin categoria (UNKNOWN):  {self.unknown}",
            f"Errores:                  {self.errors}",
        ]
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


async def categorize_pending_async(
    client: AsyncFireflyClient,
    gemini: GeminiClient,
    *,
    tag_filter: str = "mercadopago",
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
            for key, cat_name in zip(chunk_keys, predicted, strict=True):
                predictions_by_key[key] = cat_name

    chunks = [
        (unique_keys[i : i + _AI_BATCH_SIZE], unique_reps[i : i + _AI_BATCH_SIZE])
        for i in range(0, len(unique_reps), _AI_BATCH_SIZE)
    ]
    await asyncio.gather(*(_run_chunk(ck, cr) for ck, cr in chunks))

    for key in failed_keys:
        res.errors += len(grouped[key])

    to_apply: list[tuple[dict[str, Any], str]] = []
    for key, cat_name in predictions_by_key.items():
        for tx in grouped[key]:
            to_apply.append((tx, cat_name))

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
                res.classified += 1
            except Exception as exc:
                res.errors += 1
                res.details.append(f"err #{tid}: {exc}")

    if to_apply:
        await asyncio.gather(*(_apply_ai(tx, pred) for tx, pred in to_apply))
    return res
