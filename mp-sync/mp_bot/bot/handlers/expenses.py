"""Natural language expense handler with pre-confirmation inline editing and installment expansion."""
from __future__ import annotations

import asyncio
import dataclasses
import logging

from telegram import Message, Update
from telegram.constants import ChatAction, ParseMode
from telegram.ext import ContextTypes

from mp_bot.bot.context import BotRuntime, get_runtime
from mp_bot.bot.formatting import (
    format_parse_preview,
    safe_chat_action,
    safe_edit_text,
    sanitize_error,
    send_chunked_pre,
    truncate_pre,
)
from mp_bot.bot.keyboards import (
    account_picker_keyboard,
    category_picker_keyboard,
    confirm_expense_keyboard,
    edit_amount_keyboard,
    new_category_keyboard,
)
from mp_bot.bot.security import guard_callback, guard_message
from mp_bot.clients.firefly import FireflyError
from mp_bot.domain.installments import expand_installments
from mp_bot.domain.models import ParsedExpense, RecordResult
from mp_bot.domain.money import parse_amount_to_cents
from mp_bot.parser.pipeline import parse_expenses_async

log = logging.getLogger(__name__)


async def _record_op(
    rt: BotRuntime,
    result: RecordResult,
    *,
    chat_id: int | None,
    user_id: int | None,
    username: str,
) -> None:
    await asyncio.to_thread(
        rt.ledger.record_operation,
        result.action,
        row=result.row,
        status="ok" if result.action not in {"sync_failed"} else "partial",
        message=result.message,
        chat_id=chat_id,
        user_id=user_id,
        username=username,
    )


async def send_confirmation_prompt(
    *,
    rt: BotRuntime,
    message: Message,
    chat_id: int,
    user_id: int,
    transactions: list[ParsedExpense],
    warnings: list[str],
    categories: list[str],
) -> None:
    action = rt.pending_store.create(
        kind="nl_confirm",
        chat_id=chat_id,
        user_id=user_id,
        message_id=0,
        payload={
            "transactions": list(transactions),
            "warnings": list(warnings),
            "categories": list(categories),
            "aliases": [a for a in rt.settings.asset_accounts if a != "default"],
        },
    )
    preview = format_parse_preview(transactions, warnings)
    sent = await message.reply_text(
        truncate_pre(preview, prefix="Necesito confirmacion antes de guardar:\n"),
        parse_mode=ParseMode.HTML,
        reply_markup=confirm_expense_keyboard(action.token, transactions),
    )
    rt.pending_store.set_message_id(action.token, sent.message_id)


async def handle_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    chat_id = update.effective_chat.id if update.effective_chat else 0
    user_id = update.effective_user.id if update.effective_user else 0
    username = (update.effective_user.username or "") if update.effective_user else ""

    # Check if user is replying with an edited amount for an active pending confirmation
    editing = rt.pending_store.find_editing_amount(chat_id=chat_id, user_id=user_id)
    if editing is not None:
        if text.lower() in {"cancelar", "/cancelar", "volver"}:
            editing.editing_field = ""
            txs = editing.payload["transactions"]
            preview = format_parse_preview(txs, editing.payload.get("warnings", []))
            sent = await update.message.reply_text(
                truncate_pre(preview, prefix="Edicion cancelada. Confirmar antes de guardar:\n"),
                parse_mode=ParseMode.HTML,
                reply_markup=confirm_expense_keyboard(editing.token, txs),
            )
            rt.pending_store.set_message_id(editing.token, sent.message_id)
            return
        cents = parse_amount_to_cents(text)
        if cents is None or cents == 0:
            await update.message.reply_text(
                "Monto invalido. Escribi solo el monto (ej: 15000 o 15.5k) o 'cancelar'."
            )
            return
        txs = editing.payload["transactions"]
        first = txs[0]
        signed = abs(cents) if first.tx_type in {"ingreso", "transferencia"} else -abs(cents)
        txs[0] = dataclasses.replace(first, amount_cents=signed)
        editing.editing_field = ""
        preview = format_parse_preview(txs, editing.payload.get("warnings", []))
        sent = await update.message.reply_text(
            truncate_pre(preview, prefix="Monto actualizado. Confirmar antes de guardar:\n"),
            parse_mode=ParseMode.HTML,
            reply_markup=confirm_expense_keyboard(editing.token, txs),
        )
        rt.pending_store.set_message_id(editing.token, sent.message_id)
        return

    if text[0] in {"[", "{", "`"}:
        from mp_bot.bot.handlers.documents import extract_inline_mp_json, handle_inline_json_import

        inline_json, json_err = extract_inline_mp_json(text)
        if json_err:
            await update.message.reply_text(json_err)
            return
        if inline_json is not None:
            await handle_inline_json_import(update, context, inline_json)
            return

    await safe_chat_action(context.bot, chat_id, ChatAction.TYPING)

    try:
        cats_raw = await rt.firefly.list_categories()
        cats = [c["attributes"]["name"] for c in cats_raw]
        if not cats:
            await update.message.reply_text(
                "No hay categorias en Firefly. Corre /aprender o el seeder primero."
            )
            return

        parsed_result = await parse_expenses_async(
            text,
            llm_client=rt.gemini,
            categories=cats,
            account_aliases=[a for a in rt.settings.asset_accounts if a != "default"],
            default_currency=rt.settings.currency,
        )
        if parsed_result.errors and not parsed_result.transactions:
            await update.message.reply_text(parsed_result.errors[0])
            return
        if not parsed_result.transactions or all(p.amount_cents == 0 for p in parsed_result.transactions):
            await update.message.reply_text(
                "No detecte un monto. Ej: '7000 chino' o 'ayer 15k nafta'."
            )
            return

        if parsed_result.needs_confirmation:
            await send_confirmation_prompt(
                rt=rt,
                message=update.message,
                chat_id=chat_id,
                user_id=user_id,
                transactions=parsed_result.transactions,
                warnings=parsed_result.warnings,
                categories=cats,
            )
            return

        if len(parsed_result.transactions) > 1:
            results = []
            for item in parsed_result.transactions:
                res = await rt.sync.record_expense(item)
                results.append(res)
                await _record_op(rt, res, chat_id=chat_id, user_id=user_id, username=username)
            await send_chunked_pre(update.message, "\n\n".join(r.summary() for r in results))
            return

        parsed = parsed_result.transactions[0]
        cat_exists = parsed.category and any(c.lower() == parsed.category.lower() for c in cats)
        if parsed.category and not cat_exists:
            action = rt.pending_store.create(
                kind="nl_cat",
                chat_id=chat_id,
                user_id=user_id,
                message_id=0,
                payload={"parsed": parsed},
            )
            sent = await update.message.reply_text(
                f"La categoria '{parsed.category}' no existe en Firefly.\n"
                "Queres crearla antes de guardar el gasto?",
                reply_markup=new_category_keyboard(action.token, parsed.category),
            )
            rt.pending_store.set_message_id(action.token, sent.message_id)
            return

        result = await rt.sync.record_expense(parsed)
        await _record_op(rt, result, chat_id=chat_id, user_id=user_id, username=username)
    except FireflyError as exc:
        log.warning("Firefly error en handle_other: %s", exc)
        await update.message.reply_text(sanitize_error(exc, prefix="Firefly error"))
        return
    except Exception as exc:
        log.exception("NL expense fallo")
        await update.message.reply_text(sanitize_error(exc))
        return

    await send_chunked_pre(update.message, result.summary())


async def on_nl_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    username = (query.from_user.username or "") if query.from_user else ""
    msg_id = query.message.message_id if query.message else None

    action, err = rt.pending_store.get(
        token,
        chat_id=chat_id,
        user_id=user_id,
        message_id=msg_id,
        expected_kind="nl_confirm",
        pop=(verb == "cancel"),
    )
    if err or action is None:
        await safe_edit_text(query, err or "Sesion expirada.")
        return

    txs: list[ParsedExpense] = action.payload["transactions"]
    warnings: list[str] = action.payload.get("warnings", [])

    if verb == "cancel":
        await safe_edit_text(query, "Cancelado. No guarde nada.")
        return

    if verb == "ecat":
        cats: list[str] = action.payload.get("categories", [])
        await safe_edit_text(
            query,
            "Elegi la categoria:",
            reply_markup=category_picker_keyboard(token, cats),
        )
        return

    if verb == "scat" and len(parts) == 4:
        cats = action.payload.get("categories", [])
        try:
            idx = int(parts[3])
        except ValueError:
            await safe_edit_text(query, "Categoria invalida.")
            return
        new_cat = "" if idx < 0 else (cats[idx] if 0 <= idx < len(cats) else txs[0].category)
        txs[0] = dataclasses.replace(txs[0], category=new_cat)
        preview = format_parse_preview(txs, warnings)
        await safe_edit_text(
            query,
            truncate_pre(preview, prefix="Necesito confirmacion antes de guardar:\n"),
            parse_mode=ParseMode.HTML,
            reply_markup=confirm_expense_keyboard(token, txs),
        )
        return

    if verb == "eacc":
        aliases: list[str] = action.payload.get("aliases", [])
        await safe_edit_text(
            query,
            "Elegi la cuenta origen:",
            reply_markup=account_picker_keyboard(token, aliases),
        )
        return

    if verb == "sacc" and len(parts) == 4:
        aliases = action.payload.get("aliases", [])
        try:
            idx = int(parts[3])
        except ValueError:
            await safe_edit_text(query, "Cuenta invalida.")
            return
        if 0 <= idx < len(aliases):
            txs[0] = dataclasses.replace(txs[0], account=aliases[idx])
        preview = format_parse_preview(txs, warnings)
        await safe_edit_text(
            query,
            truncate_pre(preview, prefix="Necesito confirmacion antes de guardar:\n"),
            parse_mode=ParseMode.HTML,
            reply_markup=confirm_expense_keyboard(token, txs),
        )
        return

    if verb == "eamt":
        rt.pending_store.clear_editing_for(chat_id=chat_id, user_id=user_id)
        action.editing_field = "amount"
        await safe_edit_text(
            query,
            "Escribi el nuevo monto en un mensaje (ej: 15000 o 12.5k), o toca Cancelar.",
            reply_markup=edit_amount_keyboard(token),
        )
        return

    if verb == "back":
        action.editing_field = ""
        preview = format_parse_preview(txs, warnings)
        await safe_edit_text(
            query,
            truncate_pre(preview, prefix="Necesito confirmacion antes de guardar:\n"),
            parse_mode=ParseMode.HTML,
            reply_markup=confirm_expense_keyboard(token, txs),
        )
        return

    to_save: list[ParsedExpense] = txs
    if verb == "split":
        if len(txs) == 1 and txs[0].installment_total > 1:
            to_save = expand_installments(txs[0], txs[0].installment_total)
    elif verb != "ok":
        await safe_edit_text(query, "Opcion no reconocida.")
        return

    action.in_flight = True
    results: list[RecordResult] = []
    errors: list[str] = []
    try:
        for i, item in enumerate(to_save, 1):
            try:
                res = await rt.sync.record_expense(item)
                results.append(res)
                await _record_op(rt, res, chat_id=chat_id, user_id=user_id, username=username)
            except Exception as exc:
                log.exception("NL confirm fallo en item %d/%d", i, len(to_save))
                errors.append(f"Item {i}/{len(to_save)}: {sanitize_error(exc)}")
    finally:
        action.in_flight = False

    if not results and errors:
        await safe_edit_text(query, errors[0])
        return

    rt.pending_store.delete(token)
    summary_parts = [r.summary() for r in results]
    if errors:
        summary_parts.append("Errores parciales:\n" + "\n".join(errors))
    summary_text = "\n\n".join(summary_parts)
    await safe_edit_text(query, truncate_pre(summary_text), parse_mode=ParseMode.HTML)


async def on_cat_confirm(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_callback(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    query = update.callback_query
    if query is None:
        return
    await query.answer()

    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await safe_edit_text(query, "Opcion no reconocida.")
        return

    verb, token = parts[1], parts[2]
    chat_id = update.effective_chat.id if update.effective_chat else 0
    user_id = update.effective_user.id if update.effective_user else 0
    username = (query.from_user.username or "") if query.from_user else ""
    msg_id = query.message.message_id if query.message else None

    action, err = rt.pending_store.get(
        token,
        chat_id=chat_id,
        user_id=user_id,
        message_id=msg_id,
        expected_kind="nl_cat",
        pop=(verb == "cancel"),
    )
    if err or action is None:
        await safe_edit_text(query, err or "Sesion expirada.")
        return

    if verb == "cancel":
        await safe_edit_text(query, "Cancelado. No guarde nada.")
        return

    parsed: ParsedExpense = action.payload["parsed"]
    action.in_flight = True
    try:
        if verb == "create":
            try:
                await rt.firefly.get_or_create_category(parsed.category)
            except Exception as exc:
                log.exception("Error creando categoria")
                await safe_edit_text(query, sanitize_error(exc, prefix="Error creando categoria"))
                return
        elif verb == "skip":
            parsed = dataclasses.replace(parsed, category="")
        else:
            await safe_edit_text(query, "Opcion no reconocida.")
            return

        try:
            result = await rt.sync.record_expense(parsed)
            await _record_op(rt, result, chat_id=chat_id, user_id=user_id, username=username)
        except Exception as exc:
            log.exception("Error guardando tras crear categoria")
            await safe_edit_text(query, sanitize_error(exc))
            return
        rt.pending_store.delete(token)
    finally:
        action.in_flight = False

    await safe_edit_text(query, truncate_pre(result.summary()), parse_mode=ParseMode.HTML)
