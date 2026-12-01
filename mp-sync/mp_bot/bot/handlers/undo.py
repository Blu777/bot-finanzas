"""Interactive, Firefly-first /deshacer command allowing selection among recent movements."""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.ext import ContextTypes

from mp_bot.bot.context import get_runtime
from mp_bot.bot.keyboards import undo_confirm_keyboard, undo_selector_keyboard
from mp_bot.bot.security import guard_callback, guard_message
from mp_bot.domain.money import cents_to_display

log = logging.getLogger(__name__)


async def cmd_deshacer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    assert update.message is not None
    entries = await asyncio.to_thread(rt.ledger.recent_entries, 5)
    if not entries:
        await update.message.reply_text("No hay entradas en el ledger.")
        return

    chat_id = update.effective_chat.id if update.effective_chat else 0
    user_id = update.effective_user.id if update.effective_user else 0
    action = rt.pending_store.create(
        kind="undo_select",
        chat_id=chat_id,
        user_id=user_id,
        message_id=0,
        payload={"ids": [e._row_index for e in entries]},
    )
    sent = await update.message.reply_text(
        "Elegi que movimiento queres deshacer:",
        reply_markup=undo_selector_keyboard(action.token, entries),
    )
    rt.pending_store.set_message_id(action.token, sent.message_id)


async def on_undo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_callback(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    query = update.callback_query
    assert query is not None
    await query.answer()

    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await query.edit_message_text("Accion invalida.")
        return

    verb = parts[1]
    token = parts[2]
    chat_id = update.effective_chat.id if update.effective_chat else 0
    user_id = update.effective_user.id if update.effective_user else 0
    msg_id = query.message.message_id if query.message else None

    action, err = rt.pending_store.get(
        token,
        chat_id=chat_id,
        user_id=user_id,
        message_id=msg_id,
        pop=(verb in {"cancel", "ok"}),
    )
    if err or action is None:
        await query.edit_message_text(err or "Sesion expirada.")
        return

    if verb == "cancel":
        await query.edit_message_text("Deshacer cancelado.")
        return

    if len(parts) < 4 or not parts[3].isdigit():
        await query.edit_message_text("Movimiento invalido.")
        return
    row_id = int(parts[3])

    if verb == "pick":
        entry = await asyncio.to_thread(rt.ledger.get_by_id, row_id)
        if entry is None:
            rt.pending_store.delete(token)
            await query.edit_message_text("Ese movimiento ya no existe.")
            return
        amt = cents_to_display(entry.amount_cents, entry.currency)
        ff_info = f" (Firefly #{entry.firefly_id})" if entry.firefly_id else " (solo local)"
        await query.edit_message_text(
            f"Confirmar borrado de #{entry._row_index}:\n"
            f"{entry.date} | {amt} | {entry.description}{ff_info}",
            reply_markup=undo_confirm_keyboard(token, row_id),
        )
        return

    if verb == "ok":
        removed, ff_note = await rt.sync.undo_entry(row_id)
        if removed is None:
            await query.edit_message_text(ff_note)
            return
        amt = cents_to_display(removed.amount_cents, removed.currency)
        text = (
            f"Borrado del ledger: #{removed._row_index} {removed.date} "
            f"{removed.description} {amt}\n{ff_note}"
        )
        await asyncio.to_thread(
            rt.ledger.record_operation,
            "undo",
            row=removed,
            status="ok",
            message=text,
            chat_id=chat_id,
            user_id=user_id,
            username=(query.from_user.username or "") if query.from_user else "",
        )
        await query.edit_message_text(text)
        return

    await query.edit_message_text("Opcion no reconocida.")
