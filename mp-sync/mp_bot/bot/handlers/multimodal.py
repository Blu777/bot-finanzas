"""Multimodal handlers: voice notes / audio and receipt/transfer photos via Gemini."""
from __future__ import annotations

import logging
from datetime import date

from telegram import Update
from telegram.constants import ChatAction
from telegram.ext import ContextTypes

from mp_bot.bot.context import get_runtime
from mp_bot.bot.formatting import safe_chat_action, sanitize_error
from mp_bot.bot.handlers.expenses import send_confirmation_prompt
from mp_bot.bot.security import guard_message

log = logging.getLogger(__name__)

_MAX_AUDIO_BYTES = 5 * 1024 * 1024
_ALLOWED_AUDIO_MIMES = frozenset(
    {
        "audio/ogg",
        "audio/opus",
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/m4a",
        "audio/x-m4a",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
        "audio/flac",
        "audio/aac",
    }
)


async def handle_voice_or_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    msg = update.message
    if not msg:
        return
    if rt.gemini is None:
        await msg.reply_text("GEMINI_API_KEY no configurada para interpretar notas de voz.")
        return

    media = msg.voice or msg.audio
    if media is None:
        return
    if media.file_size and media.file_size > _MAX_AUDIO_BYTES:
        await msg.reply_text("El audio supera el limite maximo de 5 MB.")
        return

    mime = (getattr(media, "mime_type", None) or "audio/ogg").split(";")[0].strip().lower()
    if mime not in _ALLOWED_AUDIO_MIMES:
        await msg.reply_text(f"Formato de audio no soportado ({mime}).")
        return
    await safe_chat_action(context.bot, msg.chat_id, ChatAction.TYPING)
    await msg.reply_text("Escuchando nota de voz...")

    try:
        tg_file = await media.get_file()
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        if not raw_bytes:
            await msg.reply_text("El audio esta vacio.")
            return
        if len(raw_bytes) > _MAX_AUDIO_BYTES:
            await msg.reply_text("El audio supera el limite maximo de 5 MB.")
            return
        cats = [c["attributes"]["name"] for c in await rt.firefly.list_categories()]
        parsed = await rt.gemini.parse_media_expense(
            raw_bytes,
            mime,
            categories=cats,
            account_aliases=[a for a in rt.settings.asset_accounts if a != "default"],
            today=date.today(),
            default_currency=rt.settings.currency,
            caption=msg.caption or "",
        )
    except Exception as exc:
        log.exception("Error procesando audio")
        await msg.reply_text(sanitize_error(exc, prefix="Error procesando audio"))
        return

    if parsed.amount_cents == 0:
        await msg.reply_text("No pude detectar un monto en el audio.")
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


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    msg = update.message
    if not msg or not msg.photo:
        return
    if rt.gemini is None:
        await msg.reply_text("GEMINI_API_KEY no configurada para analizar fotos de tickets.")
        return

    best_photo = msg.photo[-1]
    if best_photo.file_size and best_photo.file_size > rt.settings.max_upload_bytes:
        await msg.reply_text("La imagen supera el limite maximo permitido.")
        return

    await safe_chat_action(context.bot, msg.chat_id, ChatAction.TYPING)
    await msg.reply_text("Analizando ticket/comprobante...")

    try:
        tg_file = await best_photo.get_file()
        raw_bytes = bytes(await tg_file.download_as_bytearray())
        if not raw_bytes:
            await msg.reply_text("La imagen esta vacia.")
            return
        if len(raw_bytes) > rt.settings.max_upload_bytes:
            await msg.reply_text("La imagen supera el limite maximo permitido.")
            return
        cats = [c["attributes"]["name"] for c in await rt.firefly.list_categories()]
        parsed = await rt.gemini.parse_media_expense(
            raw_bytes,
            "image/jpeg",
            categories=cats,
            account_aliases=[a for a in rt.settings.asset_accounts if a != "default"],
            today=date.today(),
            default_currency=rt.settings.currency,
            caption=msg.caption or "",
        )
    except Exception as exc:
        log.exception("Error procesando foto")
        await msg.reply_text(sanitize_error(exc, prefix="Error analizando imagen"))
        return

    if parsed.amount_cents == 0:
        await msg.reply_text("No pude detectar un monto en la imagen.")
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
