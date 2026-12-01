"""Categorizador de transacciones usando Google Gemini."""
from __future__ import annotations

import json
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from google import genai

from firefly_client import FireflyClient
from gemini_config import DEFAULT_GEMINI_MODEL, low_latency_config
from mp_classifier import classify_mp_movement
from retry_utils import call_with_retries


log = logging.getLogger(__name__)

_MAX_TAG_WORKERS = 8


SYSTEM_PROMPT = (
    "Clasificador de transacciones AR (es). Recibis categorias conocidas y "
    "descripciones (una por linea con indice). Devolves SOLO un JSON array de "
    "strings: el nombre EXACTO de categoria por cada tx en orden. "
    "Usa un nombre conocido o inventa uno nuevo corto si ninguna encaja bien. "
    "Dejar vacio ('') si no hay ni idea."
)


@dataclass
class GeminiResult:
    deterministic: int = 0
    classified: int = 0
    unknown: int = 0
    errors: int = 0
    details: list[str] = None
    proposed_new: list[str] = None

    def __post_init__(self):
        if self.details is None:
            self.details = []
        if self.proposed_new is None:
            self.proposed_new = []

    def summary(self) -> str:
        lines = [
            f"Categorizadas por reglas: {self.deterministic}",
            f"Categorizadas por IA:     {self.classified}",
            f"Sin categoria (UNKNOWN):  {self.unknown}",
            f"Errores:                  {self.errors}",
        ]
        if self.proposed_new:
            lines.append(f"Categorias nuevas propuestas (no creadas): {', '.join(self.proposed_new)}")
        if self.details:
            lines.append("")
            lines.append("Detalle:")
            lines.extend(f"- {d}" for d in self.details[:8])
            if len(self.details) > 8:
                lines.append(f"... y {len(self.details) - 8} mas")
        return "\n".join(lines)


def _signed_amount_cents(j: dict) -> int:
    try:
        dec = abs(Decimal(str(j.get("amount") or "0")))
    except (InvalidOperation, ValueError, TypeError):
        return 0
    cents = int((dec * Decimal(100)).to_integral_value(rounding=ROUND_HALF_UP))
    j_type = (j.get("type") or "").strip().lower()
    if j_type == "withdrawal":
        return -cents
    return cents


def _format_tx_for_prompt(t: dict) -> dict:
    """Extrae campos utiles para clasificar por patrones (dia/monto/descripcion)."""
    j = t["attributes"]["transactions"][0]
    desc = (j.get("description") or "").strip()
    if len(desc) > 80:
        desc = desc[:80]
    date_raw = (j.get("date") or "")[:10]
    weekday = ""
    if date_raw:
        try:
            # YYYY-MM-DD -> Monday..Sunday
            weekday = datetime.strptime(date_raw, "%Y-%m-%d").strftime("%A")
        except ValueError:
            weekday = ""
    amount_raw = j.get("amount")
    amount_abs = ""
    try:
        amount_abs = f"{abs(float(amount_raw)):.2f}"
    except (TypeError, ValueError):
        amount_abs = ""
    return {
        "id": t["id"],
        "description": desc,
        "full_description": (j.get("description") or "").strip(),
        "signed_cents": _signed_amount_cents(j),
        "date": date_raw,
        "weekday": weekday,
        "amount": amount_abs,
    }


def _build_prompt(txs: list[dict], categories: list[str]) -> str:
    cats_block = "\n".join(f"{i}:{c}" for i, c in enumerate(categories))
    txs_block = "\n".join(
        f"{i}: desc={t['description']} | date={t.get('date','')} | day={t.get('weekday','')} | amount={t.get('amount','')}"
        for i, t in enumerate(txs)
    )
    return f"Categorias:\n{cats_block}\n\nTxs:\n{txs_block}"


def categorize_pending(
    client: FireflyClient,
    gemini_api_key: str,
    *,
    tag_filter: str = "mercadopago",
    model: str = DEFAULT_GEMINI_MODEL,
    rule_group_id: str | int | None = None,
) -> GeminiResult:
    """Busca transacciones taggeadas con `tag_filter` sin categoria y las clasifica con Gemini."""
    res = GeminiResult()

    # 1. listar candidatos: tag mercadopago + sin categoria + sin tag de IA-miss
    query = f'tag_is:"{tag_filter}" has_no_category:true -tag_is:"ai-miss"'
    txs_raw = client.search_transactions(query, limit=200)
    if not txs_raw:
        log.info("Sin transacciones pendientes con tag=%s", tag_filter)
        return res

    txs = [_format_tx_for_prompt(t) for t in txs_raw]
    log.info("Pendientes a clasificar: %d", len(txs))

    # 2. categorias disponibles
    cats = [c["attributes"]["name"] for c in client.list_categories()]
    cats_map = {c.lower(): c for c in cats}

    # 2b. Reglas deterministicas y flujos no operativos antes de llamar a Gemini
    det_matches: list[tuple[dict, str, bool]] = []
    ai_txs: list[dict] = []
    for tx in txs:
        cls = classify_mp_movement(tx["full_description"], tx["signed_cents"])
        if cls.matched_rule and cls.categoria:
            if cls.categoria.lower() not in cats_map:
                client.get_or_create_category(cls.categoria)
                cats.append(cls.categoria)
                cats_map[cls.categoria.lower()] = cls.categoria
            det_matches.append((tx, cats_map[cls.categoria.lower()], cls.es_gasto_operativo))
        else:
            ai_txs.append(tx)

    if det_matches:
        with ThreadPoolExecutor(max_workers=_MAX_TAG_WORKERS) as pool:
            det_futures = {
                pool.submit(_apply_deterministic, client, tx["id"], cat_name, is_op): tx
                for tx, cat_name, is_op in det_matches
            }
            for future in as_completed(det_futures):
                tx = det_futures[future]
                tid = tx["id"]
                try:
                    cat_applied = future.result()
                    res.deterministic += 1
                    log.info("  = #%s '%s' -> %s (regla)", tid, tx["description"][:50], cat_applied)
                except Exception as e:
                    res.errors += 1
                    res.details.append(f"err regla #{tid}: {e}")

    if not ai_txs:
        return res

    if not cats:
        res.errors += len(ai_txs)
        res.details.append("No hay categorias en Firefly. Crear primero.")
        return res

    # 3. llamada a Gemini solo para las no cubiertas por reglas deterministicas
    g = genai.Client(api_key=gemini_api_key)
    prompt = _build_prompt(ai_txs, cats)

    try:
        response = call_with_retries(
            lambda: g.models.generate_content(
                model=model,
                contents=prompt,
                config=low_latency_config(
                    model=model,
                    system_instruction=SYSTEM_PROMPT,
                    response_schema={"type": "ARRAY", "items": {"type": "STRING"}},
                ),
            ),
            attempts=3,
            base_delay=1.0,
            log=log,
            label="Gemini categorize",
        )
        data = json.loads(response.text)
    except Exception as e:
        log.exception("Gemini fallo")
        res.errors += len(ai_txs)
        res.details.append(f"Gemini error: {e}")
        return res

    if not isinstance(data, list) or len(data) != len(ai_txs):
        log.warning("Respuesta de Gemini con largo inesperado: got=%s expected=%d", data, len(ai_txs))
        res.errors += len(ai_txs)
        res.details.append(f"respuesta IA invalida (len={len(data) if isinstance(data, list) else '?'})")
        return res

    # 4. mapear nombre -> categoria y actualizar Firefly en paralelo
    with ThreadPoolExecutor(max_workers=_MAX_TAG_WORKERS) as pool:
        futures = {
            pool.submit(_apply_one, client, tx["id"], (cat_name or "").strip(), cats_map): tx
            for tx, cat_name in zip(ai_txs, data)
        }
        for future in as_completed(futures):
            tx = futures[future]
            tid = tx["id"]
            original_desc = tx["description"][:50]
            try:
                action, extra = future.result()
                if action == "classified":
                    res.classified += 1
                    log.info("  + #%s '%s' -> %s", tid, original_desc, extra)
                else:
                    res.unknown += 1
                    if extra:
                        res.details.append(f"NUEVA (sin confirmar): {original_desc} -> {extra}")
                        if extra not in res.proposed_new:
                            res.proposed_new.append(extra)
                    else:
                        res.details.append(f"UNKNOWN: {original_desc}")
            except Exception as e:
                res.errors += 1
                res.details.append(f"err #{tid}: {e}")

    return res


def _apply_deterministic(
    client: FireflyClient,
    tid: str,
    firefly_cat: str,
    es_gasto_operativo: bool,
) -> str:
    """Aplica categoria deterministica y tags sin pasar por Gemini."""
    client.update_transaction_category(tid, firefly_cat)
    _add_tag(client, tid, "rule-classified")
    if not es_gasto_operativo:
        _add_tag(client, tid, "no-operativo")
    return firefly_cat


def _apply_one(
    client: FireflyClient,
    tid: str,
    canonical: str,
    cats_map: dict[str, str],
) -> tuple[str, str]:
    """Aplica categoria/tag a una transaccion. Thread-safe (sin estado compartido).

    Retorna (action, extra):
      action='classified' -> extra = nombre de categoria aplicado
      action='unknown'    -> extra = categoria propuesta (vacio si la IA no supo)
    """
    if not canonical or canonical.lower() not in cats_map:
        _add_tag(client, tid, "ai-miss")
        proposed = canonical if canonical and canonical.lower() not in cats_map else ""
        return ("unknown", proposed)
    firefly_cat = cats_map[canonical.lower()]
    client.update_transaction_category(tid, firefly_cat)
    _add_tag(client, tid, "ai-classified")
    return ("classified", firefly_cat)


def _add_tag(client: FireflyClient, group_id: str, tag: str) -> None:
    """Agrega un tag a TODOS los journals del grupo, sin tocar otros campos."""
    data = client._get(f"/api/v1/transactions/{group_id}")
    journals = data["data"]["attributes"]["transactions"]
    new_txs = []
    for j in journals:
        existing = list(j.get("tags") or [])
        if tag in existing:
            continue
        new_txs.append({
            "transaction_journal_id": j["transaction_journal_id"],
            "tags": existing + [tag],
        })
    if not new_txs:
        return
    payload = {"apply_rules": False, "fire_webhooks": False, "transactions": new_txs}
    r = client._request(
        "PUT",
        f"/api/v1/transactions/{group_id}",
        headers=client._h(content_type=True),
        json=payload,
    )
    if r.status_code >= 300:
        raise RuntimeError(f"PUT tag -> {r.status_code}: {r.text[:200]}")
