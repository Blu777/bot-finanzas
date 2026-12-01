"""Google Gemini client for text expense parsing, batch categorization, and multimodal (voice/photo/PDF)."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from google import genai
from google.genai import types

from mp_bot.core.config import DEFAULT_GEMINI_MODEL
from mp_bot.domain.models import ParsedExpense
from mp_bot.domain.money import decimal_to_cents

log = logging.getLogger(__name__)

EXPENSE_SYSTEM_PROMPT = (
    "Extractor de movimientos financieros AR (es). Recibis texto, audio o imagen/PDF de ticket o "
    "comprobante, categorias conocidas y cuentas asset conocidas. Devolves JSON estricto:\n"
    '{"monto": number, "moneda": "ARS"|"USD", "descripcion": str, "categoria": str, "cuenta": str, '
    '"tipo": "ingreso"|"gasto"|"transferencia", "cuenta_destino": str, "fecha": "YYYY-MM-DD"}\n'
    "- monto: numero positivo sin signo. Si no hay monto claro devolve 0.\n"
    "- moneda: codigo ISO ('ARS' o 'USD'). Respetar dolares/USD/U$S si se mencionan.\n"
    "- tipo: 'gasto' si sale dinero; 'ingreso' si entra; 'transferencia' entre cuentas propias.\n"
    "- cuenta: alias corto de cuenta origen (ej: Efectivo, Banco, MP). Default 'MP'.\n"
    "- descripcion: comercio o concepto limpio en Title Case.\n"
    "- categoria: nombre EXACTO de categoria conocida que mejor encaje, o nueva corta si ninguna sirve. "
    "Usar 'Comida Trabajo' SOLO si menciona explicitamente trabajo/oficina/vianda/laburo; "
    "helados, cafes, bares, restaurantes y salidas van en 'Salidas' o 'Alimentos y Gastronomía'.\n"
    "- fecha: YYYY-MM-DD (usar la fecha del ticket/comprobante si aparece; si no, la fecha de hoy)."
)

EXPENSE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "monto": {"type": "NUMBER"},
        "moneda": {"type": "STRING"},
        "descripcion": {"type": "STRING"},
        "categoria": {"type": "STRING"},
        "cuenta": {"type": "STRING"},
        "tipo": {"type": "STRING", "enum": ["ingreso", "gasto", "transferencia"]},
        "cuenta_destino": {"type": "STRING"},
        "fecha": {"type": "STRING"},
    },
    "required": ["monto", "moneda", "descripcion", "categoria", "cuenta", "tipo", "fecha"],
}

CATEGORIZER_SYSTEM_PROMPT = (
    "Clasificador de transacciones AR (es). Recibis categorias conocidas y "
    "descripciones (una por linea con indice). Devolves SOLO un JSON array de "
    "strings: el nombre EXACTO de categoria por cada tx en orden. "
    "Usa 'Comida Trabajo' SOLO para almuerzos/viandas de trabajo/oficina; "
    "helados, cafes, bares y restaurantes van en 'Salidas' o 'Alimentos y Gastronomía'; "
    "compras en Amazon/MercadoLibre van en 'Compras online' (no 'Delivery'). "
    "Usa un nombre conocido o inventa uno nuevo corto si ninguna encaja bien. "
    "Dejar vacio ('') si no hay ni idea."
)


def _supports_thinking_level(model: str) -> bool:
    normalized = model.lower()
    return normalized.startswith("gemini-3") and "flash" in normalized


def _supports_thinking_budget(model: str) -> bool:
    return "gemini-2.5-flash" in model.lower()


def low_latency_config(
    *,
    model: str,
    system_instruction: str,
    response_schema: dict[str, Any],
    response_mime_type: str = "application/json",
    temperature: float = 0.0,
) -> types.GenerateContentConfig:
    kwargs: dict[str, Any] = {
        "system_instruction": system_instruction,
        "response_mime_type": response_mime_type,
        "response_schema": response_schema,
        "temperature": temperature,
    }
    if _supports_thinking_level(model):
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
    elif _supports_thinking_budget(model):
        kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
    return types.GenerateContentConfig(**kwargs)


class GeminiClient:
    """Async wrapper over google-genai SDK with bounded retries."""

    def __init__(self, api_key: str, *, model: str = DEFAULT_GEMINI_MODEL):
        self.api_key = api_key
        self.model = model or DEFAULT_GEMINI_MODEL
        self._sdk_client = genai.Client(api_key=api_key)

    async def _generate_json(
        self,
        *,
        contents: Any,
        system_instruction: str,
        response_schema: dict[str, Any],
        label: str,
        attempts: int = 3,
    ) -> Any:
        config = low_latency_config(
            model=self.model,
            system_instruction=system_instruction,
            response_schema=response_schema,
        )
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                resp = await asyncio.to_thread(
                    self._sdk_client.models.generate_content,
                    model=self.model,
                    contents=contents,
                    config=config,
                )
                return json.loads(resp.text or "{}")
            except Exception as exc:
                last_exc = exc
                if attempt >= attempts:
                    break
                delay = min(8.0, 1.0 * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                log.warning("%s fallo (intento %d/%d), reintentando en %.1fs: %s", label, attempt, attempts, delay, exc)
                await asyncio.sleep(delay)
        assert last_exc is not None
        raise last_exc

    @staticmethod
    def _build_context_header(
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
    ) -> str:
        return (
            f"Hoy: {today.isoformat()}\n"
            f"Moneda default: {default_currency.upper()}\n"
            "Categorias:\n"
            + "\n".join(f"{i}:{c}" for i, c in enumerate(categories))
            + "\n\nCuentas asset conocidas:\n"
            + "\n".join(f"- {a}" for a in account_aliases)
        )

    @staticmethod
    def _to_parsed_expense(
        data: dict[str, Any],
        *,
        raw_text: str,
        categories: list[str],
        today: date,
        default_currency: str,
        force_confirm: bool = False,
        warning: str = "",
    ) -> ParsedExpense:
        try:
            amount_dec = abs(Decimal(str(data.get("monto", data.get("amount", 0)) or 0)))
        except InvalidOperation:
            amount_dec = Decimal(0)
        amount_cents = decimal_to_cents(amount_dec)

        description = (data.get("descripcion") or data.get("description") or "").strip() or "Movimiento"
        category = (data.get("categoria") or data.get("category_name") or "").strip()
        cats_map = {c.lower(): c for c in categories}
        if category and category.lower() in cats_map:
            category = cats_map[category.lower()]

        account = (data.get("cuenta") or "").strip() or "MP"
        account_dest = (data.get("cuenta_destino") or "").strip()
        currency = (data.get("moneda") or default_currency or "ARS").strip().upper()
        if currency not in {"ARS", "USD", "EUR"}:
            currency = default_currency.upper()

        tx_type = (data.get("tipo") or "gasto").strip().lower()
        if tx_type not in {"ingreso", "gasto", "transferencia"}:
            tx_type = "gasto"

        if tx_type == "transferencia":
            signed_cents = amount_cents
        else:
            signed_cents = amount_cents if tx_type == "ingreso" else -amount_cents
            stripped = raw_text.strip()
            if signed_cents > 0 and stripped.startswith("-"):
                signed_cents = -signed_cents
                tx_type = "gasto"
            elif signed_cents < 0 and stripped.startswith("+"):
                signed_cents = abs(signed_cents)
                tx_type = "ingreso"

        dstr = (data.get("fecha") or data.get("date") or today.isoformat()).strip()[:10]
        try:
            datetime.strptime(dstr, "%Y-%m-%d")
        except ValueError:
            dstr = today.isoformat()

        warnings = [warning] if warning else []
        return ParsedExpense(
            amount_cents=signed_cents,
            description=description,
            category=category,
            date=dstr,
            account=account,
            account_dest=account_dest,
            tx_type=tx_type,
            currency=currency,
            confidence=0.8,
            needs_confirmation=force_confirm,
            warnings=warnings,
        )

    async def parse_text_expense(
        self,
        text: str,
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
    ) -> ParsedExpense:
        header = self._build_context_header(
            categories=categories,
            account_aliases=account_aliases,
            today=today,
            default_currency=default_currency,
        )
        prompt = f"{header}\n\nTexto del usuario:\n<<<\n{text.strip()}\n>>>"
        data = await self._generate_json(
            contents=prompt,
            system_instruction=EXPENSE_SYSTEM_PROMPT,
            response_schema=EXPENSE_RESPONSE_SCHEMA,
            label="Gemini expense parser",
        )
        return self._to_parsed_expense(
            data,
            raw_text=text,
            categories=categories,
            today=today,
            default_currency=default_currency,
        )

    async def parse_media_expense(
        self,
        data: bytes,
        mime_type: str,
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
        caption: str = "",
    ) -> ParsedExpense:
        """Extract an expense from voice audio, receipt photo, or transfer PDF."""
        header = self._build_context_header(
            categories=categories,
            account_aliases=account_aliases,
            today=today,
            default_currency=default_currency,
        )
        hint = "nota de voz" if mime_type.startswith("audio/") else "ticket o comprobante"
        prompt = f"{header}\n\nAnaliza esta {hint} y extrae el movimiento financiero."
        if caption.strip():
            prompt += f"\nNota del usuario: {caption.strip()}"

        media_part = types.Part.from_bytes(data=data, mime_type=mime_type)
        parsed_json = await self._generate_json(
            contents=[prompt, media_part],
            system_instruction=EXPENSE_SYSTEM_PROMPT,
            response_schema=EXPENSE_RESPONSE_SCHEMA,
            label=f"Gemini multimodal ({mime_type})",
        )
        return self._to_parsed_expense(
            parsed_json,
            raw_text=caption,
            categories=categories,
            today=today,
            default_currency=default_currency,
            force_confirm=True,
            warning=f"Extraido de {hint}; revisar antes de guardar.",
        )

    async def categorize_batch(
        self,
        txs: list[dict[str, Any]],
        categories: list[str],
    ) -> list[str]:
        cats_block = "\n".join(f"{i}:{c}" for i, c in enumerate(categories))
        txs_block = "\n".join(
            f"{i}: desc={t['description']} | date={t.get('date', '')} | "
            f"day={t.get('weekday', '')} | amount={t.get('amount', '')}"
            for i, t in enumerate(txs)
        )
        prompt = f"Categorias:\n{cats_block}\n\nTxs:\n{txs_block}"
        result = await self._generate_json(
            contents=prompt,
            system_instruction=CATEGORIZER_SYSTEM_PROMPT,
            response_schema={"type": "ARRAY", "items": {"type": "STRING"}},
            label="Gemini batch categorize",
        )
        if not isinstance(result, list):
            raise ValueError(f"Respuesta IA invalida: se esperaba lista, llego {type(result).__name__}")
        return [str(x or "").strip() for x in result]
