"""Interactive, Firefly-first /deshacer command supporting single entries and installment groups."""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.ext import ContextTypes

from mp_bot.bot.context import get_runtime
from mp_bot.bot.formatting import safe_edit_text
from mp_bot.bot.keyboards import undo_confirm_keyboard, undo_selector_keyboard
from mp_bot.bot.security import guard_callback, guard_message
from mp_bot.domain.money import cents_to_display

log = logging.getLogger(__name__)


async def cmd_deshacer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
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
    if query is None:
        return
    await query.answer()

    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await safe_edit_text(query, "Accion invalida.")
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
        expected_kind="undo_select",
        pop=(verb == "cancel"),
    )
    if err or action is None:
        await safe_edit_text(query, err or "Sesion expirada.")
        return

    if verb == "cancel":
        await safe_edit_text(query, "Deshacer cancelado.")
        return

    if len(parts) < 4 or not parts[3].isdigit():
        await safe_edit_text(query, "Movimiento invalido.")
        return
    row_id = int(parts[3])
    allowed_ids = action.payload.get("ids") or []
    if allowed_ids and row_id not in allowed_ids:
        await safe_edit_text(query, "Movimiento no valido para esta sesion.")
        return

    if verb == "pick":
        entry = await asyncio.to_thread(rt.ledger.get_by_id, row_id)
        if entry is None:
            rt.pending_store.delete(token)
            await safe_edit_text(query, "Ese movimiento ya no existe.")
            return
        group_count = 1
        if entry.installment_group:
            siblings = await asyncio.to_thread(
                rt.ledger.find_by_installment_group, entry.installment_group
            )
            group_count = max(1, len(siblings))
        amt = cents_to_display(entry.amount_cents, entry.currency)
        ff_info = f" (Firefly #{entry.firefly_id})" if entry.firefly_id else " (solo local)"
        await safe_edit_text(
            query,
            f"Confirmar borrado de #{entry._row_index}:\n"
            f"{entry.date} | {amt} | {entry.description}{ff_info}",
            reply_markup=undo_confirm_keyboard(token, row_id, group_count=group_count),
        )
        return

    if verb == "ok":
        action.in_flight = True
        try:
            try:
                removed, ff_note = await rt.sync.undo_entry(row_id)
            except Exception as exc:
                log.exception("Error inesperado en /deshacer (#%d): %s", row_id, exc)
                await safe_edit_text(query, "Error inesperado al deshacer el movimiento.")
                return
            if removed is None:
                await safe_edit_text(query, ff_note)
                return
            rt.pending_store.delete(token)
        finally:
            action.in_flight = False

        amt = cents_to_display(removed.amount_cents, removed.currency)
        text = (
            f"Borrado del ledger: #{removed._row_index} {removed.date} "
            f"{removed.description} {amt}\n{ff_note}"
        )
        try:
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
        except Exception as exc:
            log.exception("No se pudo registrar operacion undo (#%d): %s", row_id, exc)
        await safe_edit_text(query, text)
        return

    if verb == "okgrp":
        entry = await asyncio.to_thread(rt.ledger.get_by_id, row_id)
        if entry is None or not entry.installment_group:
            rt.pending_store.delete(token)
            await safe_edit_text(query, "No encontre un grupo de cuotas para esa entrada.")
            return
        action.in_flight = True
        try:
            deleted, errors = await rt.sync.undo_installment_group(entry.installment_group)
            if not deleted and errors:
                await safe_edit_text(query, "No se pudo borrar el grupo:\n" + "\n".join(errors[:5]))
                return
            rt.pending_store.delete(token)
        finally:
            action.in_flight = False

        lines = [f"Borradas {len(deleted)} cuota(s) del grupo."]
        if errors:
            lines.append("Errores parciales:")
            lines.extend(errors[:5])
        text = "\n".join(lines)
        try:
            await asyncio.to_thread(
                rt.ledger.record_operation,
                "undo_group",
                row=deleted[0] if deleted else None,
                status="ok" if not errors else "partial",
                message=text,
                chat_id=chat_id,
                user_id=user_id,
                username=(query.from_user.username or "") if query.from_user else "",
            )
        except Exception as exc:
            log.exception("No se pudo registrar operacion undo_group: %s", exc)
        await safe_edit_text(query, text)
        return

    await safe_edit_text(query, "Opcion no reconocida.")
