"""Google Gemini client for text expense parsing, batch categorization, and multimodal (voice/photo/PDF)."""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from google import genai
from google.genai import errors as genai_errors
from google.genai import types

from mp_bot.core.config import DEFAULT_GEMINI_MODEL
from mp_bot.domain.models import ParsedExpense
from mp_bot.domain.money import decimal_to_cents

log = logging.getLogger(__name__)

_NON_RETRYABLE_STATUS_CODES = frozenset({400, 401, 403, 404})
_CTRL_WS_RE = re.compile(r"[\r\n|]+")

EXPENSE_SYSTEM_PROMPT = (
    "Extractor de movimientos financieros AR (es). Recibis texto, audio o imagen/PDF de ticket o "
    "comprobante, categorias conocidas y cuentas asset conocidas.\n"
    "- monto: numero positivo sin signo (0 si no hay monto claro).\n"
    "- moneda: ISO ('ARS', 'USD' o 'EUR'). Respetar dolares/USD/U$S si se mencionan.\n"
    "- tipo: 'gasto' si sale dinero; 'ingreso' si entra; 'transferencia' entre cuentas propias.\n"
    "- cuenta: alias corto de cuenta origen (ej: Efectivo, Banco, MP). Default 'MP'.\n"
    "- descripcion: comercio o concepto limpio en Title Case.\n"
    "- categoria: nombre EXACTO de categoria conocida que mejor encaje, o nueva corta si ninguna sirve. "
    "Usar 'Comida Trabajo' SOLO si menciona explicitamente trabajo/oficina/vianda/laburo; "
    "helados, cafes, bares, restaurantes y salidas van en 'Salidas' o 'Alimentos y Gastronomía'.\n"
    "- fecha: YYYY-MM-DD (usar la fecha del ticket/comprobante si aparece; si no, hoy)."
)

EXPENSE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "monto": {"type": "NUMBER"},
        "moneda": {"type": "STRING", "enum": ["ARS", "USD", "EUR"]},
        "descripcion": {"type": "STRING"},
        "categoria": {"type": "STRING"},
        "cuenta": {"type": "STRING"},
        "tipo": {"type": "STRING", "enum": ["ingreso", "gasto", "transferencia"]},
        "cuenta_destino": {"type": "STRING"},
        "fecha": {"type": "STRING"},
    },
    "required": ["monto", "moneda", "descripcion", "categoria", "cuenta", "tipo", "fecha"],
}

CLASSIFY_EXPENSE_SYSTEM_PROMPT = (
    "Clasificador de gastos AR (es). Dada una descripcion y categorias conocidas, devolve la "
    "categoria mas adecuada (nombre EXACTO de las conocidas o una nueva corta) y una descripcion "
    "limpia en Title Case. Usa 'Comida Trabajo' SOLO si menciona trabajo/oficina/vianda/laburo; "
    "helados, cafes, bares y restaurantes van en 'Salidas' o 'Alimentos y Gastronomía'."
)

CLASSIFY_EXPENSE_SCHEMA: dict[str, Any] = {
    "type": "OBJECT",
    "properties": {
        "categoria": {"type": "STRING"},
        "descripcion": {"type": "STRING"},
    },
    "required": ["categoria", "descripcion"],
}

CATEGORIZER_SYSTEM_PROMPT = (
    "Clasificador de transacciones personales en Argentina (es, ARS/USD). "
    "Recibis categorias conocidas y un JSON array de transacciones con campos 'id', 'desc', 'type' ('egreso'|'ingreso'), 'date' y 'amount'. "
    "Devolves UNICAMENTE un JSON array valido de objetos {\"id\": int, \"category\": str}, uno por cada transaccion recibida, sin texto extra.\n"
    "Reglas estrictas:\n"
    "- Si no conoces un comercio argentino (ej. Leutthe, Passline, Bardito, etc.), USA Google Search para identificar su rubro real en Argentina.\n"
    "- NUNCA asignes 'Ingreso' ni 'Sueldo' a una transaccion con type='egreso'.\n"
    "- Si la descripcion es el nombre de una persona fisica (nombre y apellido) sin otro contexto y es egreso, usa 'Transferencias'. "
    "Si trae contexto entre parentesis (ej. '(Sala de ensayo)', '(Prestamo)', '(Repuestos Auriculares)'), clasifica por ese contexto.\n"
    "- 'Comida Trabajo': SOLO si menciona explicitamente trabajo/oficina/vianda/laburo.\n"
    "- 'Salidas': bares, restaurantes, cafes, heladerias, pastelerias, boliches, entradas de recitales/eventos/cine/teatro.\n"
    "- 'Supermercado': supermercados, almacenes, verdulerias, carnicerias, fiambrerias, dieteticas, autoservicios/chinos.\n"
    "- 'Ropa': tiendas de indumentaria, ropa o calzado (ej. Le Utthe, Zara, Nike, Adidas).\n"
    "- 'Compras online': Amazon, MercadoLibre, AliExpress, Shein, Tiendamia.\n"
    "- Si existen 'Suscripciones' y 'Subscripciones', usa siempre 'Suscripciones'.\n"
    "- Usa un nombre EXACTO de las categorias conocidas o inventa uno nuevo corto si ninguna encaja bien. Dejar vacio ('') si no hay ni idea."
)

CATEGORIZER_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "id": {"type": "INTEGER"},
            "category": {"type": "STRING"},
        },
        "required": ["id", "category"],
    },
}


def _sanitize_prompt_text(value: str, *, max_len: int = 120) -> str:
    cleaned = _CTRL_WS_RE.sub(" ", value or "").replace("<<<", "").replace(">>>", "")
    return re.sub(r"\s+", " ", cleaned).strip()[:max_len]


def _extract_json_array(raw_text: str) -> list[Any]:
    """Parse a JSON array from model output, tolerating markdown fences or surrounding text."""
    text = (raw_text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*\n?", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\n?```\s*$", "", text).strip()
    try:
        parsed = json.loads(text, parse_float=Decimal)
        if isinstance(parsed, list):
            return parsed
    except json.JSONDecodeError:
        pass
    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end > start:
        parsed = json.loads(text[start : end + 1], parse_float=Decimal)
        if isinstance(parsed, list):
            return parsed
    raise ValueError("No se encontro un JSON array valido en la respuesta de Gemini")


def _is_retryable_gemini_error(exc: Exception) -> bool:
    if isinstance(exc, genai_errors.APIError):
        code = getattr(exc, "code", None)
        return not (isinstance(code, int) and code in _NON_RETRYABLE_STATUS_CODES)
    return True


def _is_rate_limit_error(exc: Exception) -> bool:
    return isinstance(exc, genai_errors.APIError) and getattr(exc, "code", None) == 429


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
    """Async wrapper over google-genai SDK with timeouts and selective retries."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_GEMINI_MODEL,
        use_search: bool = True,
        text_timeout_s: float = 30.0,
        media_timeout_s: float = 60.0,
    ):
        self.api_key = api_key
        self.model = model or DEFAULT_GEMINI_MODEL
        self.use_search = use_search
        self.text_timeout_s = text_timeout_s
        self.media_timeout_s = media_timeout_s
        self._sdk_client = genai.Client(api_key=api_key)

    async def aclose(self) -> None:
        aio_client = getattr(self._sdk_client, "aio", None)
        aclose_fn = getattr(aio_client, "aclose", None)
        if callable(aclose_fn):
            try:
                await aclose_fn()
            except Exception as exc:
                log.debug("Error cerrando Gemini aio client: %s", exc)
        close_fn = getattr(self._sdk_client, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception as exc:
                log.debug("Error cerrando Gemini sync client: %s", exc)

    async def _call_model(self, *, contents: Any, config: types.GenerateContentConfig) -> Any:
        aio_client = getattr(self._sdk_client, "aio", None)
        if aio_client is not None and hasattr(aio_client, "models"):
            return await aio_client.models.generate_content(
                model=self.model,
                contents=contents,
                config=config,
            )
        return await asyncio.to_thread(
            self._sdk_client.models.generate_content,
            model=self.model,
            contents=contents,
            config=config,
        )

    async def _generate_json(
        self,
        *,
        contents: Any,
        system_instruction: str,
        response_schema: dict[str, Any],
        label: str,
        expected_type: type[dict[str, Any]] | type[list[Any]] = dict,
        timeout_s: float | None = None,
        attempts: int = 3,
    ) -> Any:
        config = low_latency_config(
            model=self.model,
            system_instruction=system_instruction,
            response_schema=response_schema,
        )
        effective_timeout = timeout_s if timeout_s is not None else self.text_timeout_s
        last_exc: Exception | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                resp = await asyncio.wait_for(
                    self._call_model(contents=contents, config=config),
                    timeout=effective_timeout,
                )
                raw_text = (getattr(resp, "text", None) or "").strip()
                if not raw_text:
                    raise ValueError(f"{label}: respuesta vacia de Gemini")
                parsed = json.loads(raw_text, parse_float=Decimal)
                if not isinstance(parsed, expected_type):
                    raise ValueError(
                        f"{label}: se esperaba {expected_type.__name__}, llego {type(parsed).__name__}"
                    )
                return parsed
            except Exception as exc:
                last_exc = exc
                if not _is_retryable_gemini_error(exc) or attempt >= attempts:
                    break
                base = 2.0 if _is_rate_limit_error(exc) else 1.0
                delay = min(12.0, base * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                log.warning(
                    "%s fallo (intento %d/%d), reintentando en %.1fs: %s",
                    label,
                    attempt,
                    attempts,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"{label}: fallo inesperado sin excepcion")

    @staticmethod
    def _build_context_header(
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
    ) -> str:
        cats_line = ", ".join(categories) if categories else "(ninguna)"
        accs_line = ", ".join(account_aliases) if account_aliases else "MP"
        return (
            f"Hoy: {today.isoformat()}\n"
            f"Moneda default: {default_currency.upper()}\n"
            f"Categorias: {cats_line}\n"
            f"Cuentas asset: {accs_line}"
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
        raw_amount = data.get("monto", data.get("amount", 0))
        try:
            amount_dec = (
                abs(raw_amount)
                if isinstance(raw_amount, Decimal)
                else abs(Decimal(str(raw_amount or 0)))
            )
            if not amount_dec.is_finite():
                amount_dec = Decimal(0)
        except (InvalidOperation, ValueError):
            amount_dec = Decimal(0)
        amount_cents = decimal_to_cents(amount_dec)

        description = (
            str(data.get("descripcion") or data.get("description") or "").strip() or "Movimiento"
        )
        category = str(data.get("categoria") or data.get("category_name") or "").strip()
        cats_map = {c.lower(): c for c in categories}
        if category and category.lower() in cats_map:
            category = cats_map[category.lower()]

        account = str(data.get("cuenta") or "").strip() or "MP"
        account_dest = str(data.get("cuenta_destino") or "").strip()
        currency = str(data.get("moneda") or default_currency or "ARS").strip().upper()
        if currency not in {"ARS", "USD", "EUR"}:
            currency = default_currency.upper()

        tx_type = str(data.get("tipo") or "gasto").strip().lower()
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

        dstr = str(data.get("fecha") or data.get("date") or today.isoformat()).strip()[:10]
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
        safe_text = _sanitize_prompt_text(text, max_len=500)
        prompt = f"{header}\n\nTexto del usuario:\n<<<\n{safe_text}\n>>>"
        data = await self._generate_json(
            contents=prompt,
            system_instruction=EXPENSE_SYSTEM_PROMPT,
            response_schema=EXPENSE_RESPONSE_SCHEMA,
            label="Gemini expense parser",
            expected_type=dict,
            timeout_s=self.text_timeout_s,
        )
        return self._to_parsed_expense(
            data,
            raw_text=text,
            categories=categories,
            today=today,
            default_currency=default_currency,
        )

    async def classify_expense(
        self,
        description: str,
        *,
        categories: list[str],
    ) -> tuple[str, str]:
        """Lightweight category + clean description enrichment for rule-parsed expenses."""
        cats_line = ", ".join(categories) if categories else "(ninguna)"
        safe_desc = _sanitize_prompt_text(description, max_len=160)
        prompt = f"Categorias: {cats_line}\nDescripcion: <<<{safe_desc}>>>"
        data = await self._generate_json(
            contents=prompt,
            system_instruction=CLASSIFY_EXPENSE_SYSTEM_PROMPT,
            response_schema=CLASSIFY_EXPENSE_SCHEMA,
            label="Gemini classify expense",
            expected_type=dict,
            timeout_s=self.text_timeout_s,
        )
        category = str(data.get("categoria") or "").strip()
        cats_map = {c.lower(): c for c in categories}
        if category and category.lower() in cats_map:
            category = cats_map[category.lower()]
        clean_desc = str(data.get("descripcion") or "").strip()
        return category, clean_desc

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
            prompt += f"\nNota del usuario:\n<<<\n{_sanitize_prompt_text(caption, max_len=300)}\n>>>"

        media_part = types.Part.from_bytes(data=data, mime_type=mime_type)
        parsed_json = await self._generate_json(
            contents=[prompt, media_part],
            system_instruction=EXPENSE_SYSTEM_PROMPT,
            response_schema=EXPENSE_RESPONSE_SCHEMA,
            label=f"Gemini multimodal ({mime_type})",
            expected_type=dict,
            timeout_s=self.media_timeout_s,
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

    async def _generate_json_with_search(
        self,
        *,
        contents: Any,
        system_instruction: str,
        label: str,
        timeout_s: float | None = None,
        attempts: int = 2,
    ) -> list[Any]:
        """Call Gemini with Google Search grounding enabled and parse a JSON array response."""
        cfg_kwargs: dict[str, Any] = {
            "system_instruction": system_instruction,
            "temperature": 0.0,
            "tools": [types.Tool(google_search=types.GoogleSearch())],
        }
        if _supports_thinking_level(self.model):
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(
                thinking_level=types.ThinkingLevel.MINIMAL
            )
        elif _supports_thinking_budget(self.model):
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(thinking_budget=0)
        config = types.GenerateContentConfig(**cfg_kwargs)
        effective_timeout = timeout_s if timeout_s is not None else max(self.text_timeout_s, 45.0)
        last_exc: Exception | None = None
        for attempt in range(1, max(1, attempts) + 1):
            try:
                resp = await asyncio.wait_for(
                    self._call_model(contents=contents, config=config),
                    timeout=effective_timeout,
                )
                raw_text = (getattr(resp, "text", None) or "").strip()
                if not raw_text:
                    raise ValueError(f"{label}: respuesta vacia de Gemini")
                return _extract_json_array(raw_text)
            except Exception as exc:
                last_exc = exc
                if not _is_retryable_gemini_error(exc) or attempt >= attempts:
                    break
                base = 2.0 if _is_rate_limit_error(exc) else 1.0
                delay = min(12.0, base * (2 ** (attempt - 1))) + random.uniform(0.0, 0.25)
                log.warning(
                    "%s (search) fallo (intento %d/%d), reintentando en %.1fs: %s",
                    label,
                    attempt,
                    attempts,
                    delay,
                    exc,
                )
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError(f"{label}: fallo inesperado sin excepcion")

    async def categorize_batch(
        self,
        txs: list[dict[str, Any]],
        categories: list[str],
    ) -> list[str]:
        if not txs:
            return []
        cats_line = ", ".join(categories)
        payload_items = []
        for i, t in enumerate(txs):
            amount_str = str(t.get("amount") or "").strip()
            signed_cents = t.get("signed_cents")
            if isinstance(signed_cents, int):
                tx_type = "egreso" if signed_cents < 0 else "ingreso"
            else:
                tx_type = "egreso" if amount_str.startswith("-") else "ingreso"
            payload_items.append(
                {
                    "id": i,
                    "desc": _sanitize_prompt_text(str(t.get("description") or ""), max_len=80),
                    "type": tx_type,
                    "date": str(t.get("date") or "")[:10],
                    "amount": amount_str,
                }
            )
        prompt = (
            f"Categorias: {cats_line}\n\n"
            f"Transacciones (JSON):\n{json.dumps(payload_items, ensure_ascii=False)}"
        )
        result: list[Any]
        if self.use_search:
            try:
                result = await self._generate_json_with_search(
                    contents=prompt,
                    system_instruction=CATEGORIZER_SYSTEM_PROMPT,
                    label="Gemini batch categorize (search)",
                )
            except Exception as exc:
                log.warning(
                    "Gemini batch categorize con Google Search fallo (%s); usando modo estructurado sin busqueda.",
                    exc,
                )
                result = await self._generate_json(
                    contents=prompt,
                    system_instruction=CATEGORIZER_SYSTEM_PROMPT,
                    response_schema=CATEGORIZER_RESPONSE_SCHEMA,
                    label="Gemini batch categorize",
                    expected_type=list,
                    timeout_s=self.text_timeout_s,
                )
        else:
            result = await self._generate_json(
                contents=prompt,
                system_instruction=CATEGORIZER_SYSTEM_PROMPT,
                response_schema=CATEGORIZER_RESPONSE_SCHEMA,
                label="Gemini batch categorize",
                expected_type=list,
                timeout_s=self.text_timeout_s,
            )
        # Support both structured [{"id": i, "category": "..."}] and legacy ["cat1", ...]
        if all(isinstance(item, dict) for item in result):
            by_id: dict[int, str] = {}
            for item in result:
                raw_id = item.get("id")
                try:
                    idx = int(raw_id)
                except (TypeError, ValueError):
                    continue
                if 0 <= idx < len(txs):
                    by_id[idx] = str(item.get("category") or "").strip()
            return [by_id.get(i, "") for i in range(len(txs))]
        return [str(x or "").strip() for x in result]
