"""Document handler for Mercado Pago CSV/JSON imports and PDF receipts/transfers."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import tempfile
from datetime import date
from pathlib import Path
from typing import Any

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from mp_bot.bot.context import get_runtime
from mp_bot.bot.formatting import code, safe_chat_action, sanitize_error, send_chunked_pre
from mp_bot.bot.handlers.expenses import send_confirmation_prompt
from mp_bot.bot.handlers.rules import send_ai_review_prompts
from mp_bot.bot.security import guard_message
from mp_bot.services.categorizer import categorize_pending_async
from mp_bot.services.importer import import_csv_file_async, import_mp_json_file_async

log = logging.getLogger(__name__)
_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)


def extract_inline_mp_json(text: str) -> tuple[str | None, str | None]:
    """Detect if a text message is a Mercado Pago JSON payload (raw or fenced).

    Returns (normalized_json_str, error_message):
    - (json_str, None) when text is a valid MP JSON payload.
    - (None, error_msg) when text clearly looks like MP JSON but has syntax errors.
    - (None, None) when text is normal natural-language input.
    """
    raw = (text or "").strip()
    if not raw:
        return None, None
    fence_match = _FENCE_RE.match(raw)
    candidate = fence_match.group(1).strip() if fence_match else raw
    if not (
        (candidate.startswith("[") and candidate.endswith("]"))
        or (candidate.startswith("{") and candidate.endswith("}"))
    ):
        return None, None

    try:
        parsed: Any = json.loads(candidate)
    except json.JSONDecodeError as exc:
        if any(k in candidate for k in ('"operation_id"', '"external_id"', '"movimientos"')):
            return None, f"JSON invalido: {exc.msg} (linea {exc.lineno}, col {exc.colno})."
        return None, None

    if isinstance(parsed, dict):
        if isinstance(parsed.get("movimientos"), list):
            return json.dumps(parsed, ensure_ascii=False), None
        if parsed.get("operation_id") or parsed.get("external_id"):
            return json.dumps([parsed], ensure_ascii=False), None
        return None, None

    if (
        isinstance(parsed, list)
        and parsed
        and all(isinstance(x, dict) for x in parsed)
        and any(x.get("operation_id") or x.get("external_id") for x in parsed)
    ):
        return json.dumps(parsed, ensure_ascii=False), None

    return None, None


async def _run_json_or_csv_import(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    target: Path,
    *,
    name: str,
    is_json: bool,
) -> None:
    rt = get_runtime(context)
    msg = update.message
    if msg is None:
        return
    try:
        importer = import_mp_json_file_async if is_json else import_csv_file_async
        result = await importer(
            target,
            client=rt.firefly,
            asset_id=rt.settings.asset_id,
            asset_accounts=rt.settings.asset_accounts,
            currency=rt.settings.currency,
            ledger=rt.ledger,
            sync_service=rt.sync,
            max_rows=rt.settings.max_import_rows,
        )
    except ValueError as exc:
        await msg.reply_text(sanitize_error(exc, prefix="Archivo invalido"))
        return
    except Exception as exc:
        log.exception("Error importando archivo %s", name)
        await msg.reply_text(sanitize_error(exc, prefix="Error importando"))
        return

    summary = result.summary()
    await asyncio.to_thread(
        rt.ledger.record_operation,
        "import_mp_json" if is_json else "import_csv",
        status="ok" if result.errors == 0 else "partial",
        message=summary,
        chat_id=msg.chat_id,
        user_id=update.effective_user.id if update.effective_user else None,
        username=(update.effective_user.username or "") if update.effective_user else "",
    )
    await send_chunked_pre(msg, summary)

    if rt.gemini is not None and result.created > 0:
        await msg.reply_text("Corriendo IA sobre las pendientes...")
        try:
            ai = await categorize_pending_async(rt.firefly, rt.gemini, ledger=rt.ledger)
        except Exception as exc:
            log.exception("Gemini fallo post-import")
            await msg.reply_text(sanitize_error(exc, prefix="Gemini error"))
            return
        await send_chunked_pre(msg, ai.summary())
        if ai.review_items:
            await send_ai_review_prompts(
                rt=rt,
                message=msg,
                chat_id=msg.chat_id,
                user_id=update.effective_user.id if update.effective_user else 0,
                review_items=ai.review_items,
            )


async def handle_inline_json_import(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    json_payload: str,
) -> None:
    msg = update.message
    if msg is None:
        return
    await safe_chat_action(context.bot, msg.chat_id, ChatAction.TYPING)
    await msg.reply_text("Recibi un bloque JSON. Procesando...")
    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / "inline_import.json"
        target.write_text(json_payload, encoding="utf-8")
        await _run_json_or_csv_import(
            update,
            context,
            target,
            name="inline_import.json",
            is_json=True,
        )


async def handle_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    msg = update.message
    if not msg or not msg.document:
        return

    doc = msg.document
    if doc.file_size and doc.file_size > rt.settings.max_upload_bytes:
        max_mb = rt.settings.max_upload_bytes / (1024 * 1024)
        await msg.reply_text(f"El archivo supera el limite maximo permitido ({max_mb:.1f} MB).")
        return

    raw_name = doc.file_name or "archivo"
    name = Path(raw_name).name or "archivo"
    lower_name = name.lower()

    if lower_name.endswith(".pdf"):
        await _handle_pdf_receipt(update, context, name=name)
        return

    if not (lower_name.endswith(".csv") or lower_name.endswith(".json")):
        await msg.reply_text(
            f"{code(name)} no es un .csv, .json ni .pdf.", parse_mode=ParseMode.HTML
        )
        return

    is_json = lower_name.endswith(".json")
    await safe_chat_action(context.bot, msg.chat_id, ChatAction.TYPING)
    await msg.reply_text(f"Recibi {code(name)}. Procesando...", parse_mode=ParseMode.HTML)

    with tempfile.TemporaryDirectory() as td:
        target = Path(td) / name
        try:
            tg_file = await doc.get_file()
            await tg_file.download_to_drive(custom_path=str(target))
        except Exception as exc:
            log.exception("Error descargando documento %s", name)
            await msg.reply_text(sanitize_error(exc, prefix="No se pudo descargar el archivo"))
            return
        if target.stat().st_size == 0:
            await msg.reply_text("El archivo esta vacio.")
            return
        if target.stat().st_size > rt.settings.max_upload_bytes:
            await msg.reply_text("El archivo descargado supera el limite maximo permitido.")
            return

        await _run_json_or_csv_import(
            update,
            context,
            target,
            name=name,
            is_json=is_json,
        )


async def _handle_pdf_receipt(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, name: str
) -> None:
    rt = get_runtime(context)
    msg = update.message
    if msg is None or msg.document is None:
        return
    if rt.gemini is None:
        await msg.reply_text("GEMINI_API_KEY no configurada para analizar PDFs.")
        return

    await safe_chat_action(context.bot, msg.chat_id, ChatAction.TYPING)
    await msg.reply_text(f"Analizando comprobante {code(name)}...", parse_mode=ParseMode.HTML)
    try:
        tg_file = await msg.document.get_file()
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        if not raw_bytes:
            await msg.reply_text("El archivo PDF esta vacio.")
            return
        if len(raw_bytes) > rt.settings.max_upload_bytes:
            await msg.reply_text("El PDF supera el limite maximo permitido.")
            return
        if not raw_bytes.startswith(b"%PDF-"):
            await msg.reply_text("El archivo no parece ser un PDF valido.")
            return
        cats = [c["attributes"]["name"] for c in await rt.firefly.list_categories()]
        parsed = await rt.gemini.parse_media_expense(
            raw_bytes,
            "application/pdf",
            categories=cats,
            account_aliases=[a for a in rt.settings.asset_accounts if a != "default"],
            today=date.today(),
            default_currency=rt.settings.currency,
            caption=msg.caption or "",
        )
    except Exception as exc:
        log.exception("Error analizando PDF %s", name)
        await msg.reply_text(sanitize_error(exc, prefix="Error leyendo PDF"))
        return

    if parsed.amount_cents == 0:
        await msg.reply_text("No pude detectar un monto en el PDF.")
        return

    await send_confirmation_prompt(
        rt=rt,
        message=msg,
        chat_id=msg.chat_id,
        user_id=update.effective_user.id if update.effective_user else 0,
        transactions=[parsed],
        warnings=parsed.warnings,
        categories=cats,
    )
