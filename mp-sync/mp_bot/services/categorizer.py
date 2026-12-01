"""Async hybrid transaction categorizer: deterministic rules first, Gemini batch second."""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from mp_bot.clients.firefly import AsyncFireflyClient
from mp_bot.clients.gemini import GeminiClient
from mp_bot.domain.money import cents_to_api_amount, decimal_to_cents
from mp_bot.parser.mp_classifier import classify_mp_movement

log = logging.getLogger(__name__)
_MAX_CONCURRENCY = 8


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
    weekday = ""
    if date_raw:
        try:
            weekday = datetime.strptime(date_raw, "%Y-%m-%d").strftime("%A")
        except ValueError:
            weekday = ""
    signed_cents = _signed_amount_cents(j)
    return {
        "id": str(t["id"]),
        "description": desc,
        "full_description": full_desc,
        "signed_cents": signed_cents,
        "date": date_raw,
        "weekday": weekday,
        "amount": cents_to_api_amount(signed_cents),
    }


async def categorize_pending_async(
    client: AsyncFireflyClient,
    gemini: GeminiClient,
    *,
    tag_filter: str = "mercadopago",
) -> GeminiResult:
    res = GeminiResult()
    query = f'tag_is:"{tag_filter}" has_no_category:true -tag_is:"ai-miss"'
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
        else:
            ai_txs.append(tx)

    sem = asyncio.Semaphore(_MAX_CONCURRENCY)

    async def _apply_det(tx: dict[str, Any], cat_name: str, is_op: bool) -> None:
        async with sem:
            try:
                await client.update_transaction_category(tx["id"], cat_name)
                await client.add_tag(tx["id"], "rule-classified")
                if not is_op:
                    await client.add_tag(tx["id"], "no-operativo")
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

    try:
        predicted = await gemini.categorize_batch(ai_txs, cats)
    except Exception as exc:
        log.exception("Gemini categorize_batch fallo")
        res.errors += len(ai_txs)
        res.details.append(f"Gemini error: {exc}")
        return res

    if len(predicted) != len(ai_txs):
        res.errors += len(ai_txs)
        res.details.append(f"respuesta IA invalida (len={len(predicted)}, expected={len(ai_txs)})")
        return res

    async def _apply_ai(tx: dict[str, Any], cat_name: str) -> None:
        async with sem:
            tid = tx["id"]
            short_desc = tx["description"][:50]
            try:
                if not cat_name or cat_name.lower() not in cats_map:
                    await client.add_tag(tid, "ai-miss")
                    res.unknown += 1
                    if cat_name:
                        res.details.append(f"NUEVA (sin confirmar): {short_desc} -> {cat_name}")
                        if cat_name not in res.proposed_new:
                            res.proposed_new.append(cat_name)
                    else:
                        res.details.append(f"UNKNOWN: {short_desc}")
                    return

                canonical = cats_map[cat_name.lower()]
                await client.update_transaction_category(tid, canonical)
                await client.add_tag(tid, "ai-classified")
                res.classified += 1
            except Exception as exc:
                res.errors += 1
                res.details.append(f"err #{tid}: {exc}")

    await asyncio.gather(*(_apply_ai(tx, pred) for tx, pred in zip(ai_txs, predicted, strict=True)))
    return res
