"""Firefly III category, rule, and AI categorization commands."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from telegram import Message, Update
from telegram.ext import ContextTypes

from mp_bot.bot.context import BotRuntime, get_runtime
from mp_bot.bot.formatting import (
    safe_edit_text,
    sanitize_error,
    send_chunked_pre,
    send_chunked_text,
)
from mp_bot.bot.keyboards import (
    ai_review_category_keyboard,
    ai_review_initial_keyboard,
    ai_review_rule_prompt_keyboard,
)
from mp_bot.bot.security import guard_callback, guard_message
from mp_bot.clients.firefly import FireflyError
from mp_bot.domain.money import normalize_description
from mp_bot.services.categorizer import categorize_pending_async

log = logging.getLogger(__name__)
_MAX_AI_REVIEW_PROMPTS = 5


async def cmd_categorias(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    try:
        cats = await rt.firefly.list_categories()
    except FireflyError as exc:
        log.warning("Error listando categorias: %s", exc)
        await update.message.reply_text(sanitize_error(exc))
        return
    if not cats:
        await update.message.reply_text("No hay categorias todavia.")
        return
    lines = [f"- {c['attributes']['name']}" for c in cats]
    await send_chunked_text(update.message, "Categorias:\n" + "\n".join(lines))


async def cmd_reglas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    title = rt.settings.rule_group_title
    try:
        group = await rt.firefly.get_or_create_rule_group(title)
        rules = await rt.firefly.list_rules(group["id"])
    except FireflyError as exc:
        log.warning("Error listando reglas: %s", exc)
        await update.message.reply_text(sanitize_error(exc))
        return
    if not rules:
        await update.message.reply_text(f"Grupo '{title}' sin reglas.")
        return
    lines = [f"#{r['id']}  {r['attributes']['title']}" for r in rules]
    await send_chunked_text(update.message, f"Reglas en '{title}':\n" + "\n".join(lines))


async def cmd_aprender(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    text = (update.message.text or "").removeprefix("/aprender").strip()
    if "=>" not in text:
        await update.message.reply_text(
            "Uso:  /aprender <palabra clave> => <Categoria>\n"
            "Ej:   /aprender carrefour => Supermercado"
        )
        return
    kw_part, cat_part = text.split("=>", 1)
    keyword = kw_part.strip()
    category = cat_part.strip()
    if not keyword or not category:
        await update.message.reply_text("Palabra clave y categoria no pueden estar vacias.")
        return

    try:
        await rt.firefly.get_or_create_category(category)
        group = await rt.firefly.get_or_create_rule_group(rt.settings.rule_group_title)
        existing = await rt.firefly.find_rule_by_title(group["id"], f"{keyword} -> {category}")
        if existing:
            await update.message.reply_text(
                f"Ya existe la regla #{existing['id']}: {existing['attributes']['title']}"
            )
            return
        rule = await rt.firefly.create_keyword_to_category_rule(group["id"], keyword, category)
    except FireflyError as exc:
        log.warning("Error creando regla: %s", exc)
        await update.message.reply_text(sanitize_error(exc, prefix="Error creando regla"))
        return

    norm_kw = normalize_description(keyword)
    if norm_kw:
        await asyncio.to_thread(
            rt.ledger.set_cached_merchant_category, norm_kw, -1, category, source="aprender"
        )

    await update.message.reply_text(
        f"OK. Regla #{rule['id']} creada: '{keyword}' -> '{category}'\n"
        "Se aplicara automaticamente en proximos imports."
    )


async def cmd_borrar_regla(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    args = context.args or []
    if not args or not args[0].isdigit():
        await update.message.reply_text("Uso: /borrar_regla <id>")
        return
    rid = int(args[0])
    try:
        await rt.firefly.delete_rule(rid)
    except FireflyError as exc:
        log.warning("Error borrando regla %s: %s", rid, exc)
        await update.message.reply_text(sanitize_error(exc))
        return
    await update.message.reply_text(f"Regla #{rid} borrada.")


async def send_ai_review_prompts(
    *,
    rt: BotRuntime,
    message: Message,
    chat_id: int,
    user_id: int,
    review_items: list[dict[str, Any]],
    max_items: int = _MAX_AI_REVIEW_PROMPTS,
) -> None:
    """Send up to max_items 1-tap review cards for AI-classified or UNKNOWN merchants."""
    if not review_items:
        return
    try:
        cats = [c["attributes"]["name"] for c in await rt.firefly.list_categories()]
    except FireflyError as exc:
        log.warning("No se pudieron listar categorias para revision IA: %s", exc)
        return
    if not cats:
        return

    shown = review_items[:max_items]
    for item in shown:
        group_ids = list(item.get("group_ids") or [])
        if not group_ids:
            continue
        desc = str(item.get("description") or "").strip() or "Movimiento"
        amt = str(item.get("amount") or "")
        tx_date = str(item.get("date") or "")[:10]
        cur_cat = str(item.get("category") or "").strip()
        count_note = f" (x{len(group_ids)})" if len(group_ids) > 1 else ""
        action = rt.pending_store.create(
            kind="ai_review",
            chat_id=chat_id,
            user_id=user_id,
            message_id=0,
            payload={
                "group_ids": group_ids,
                "description": desc,
                "norm_key": str(item.get("norm_key") or normalize_description(desc)),
                "sign": int(item.get("sign") or -1),
                "category": cur_cat,
                "categories": cats,
            },
        )
        if cur_cat:
            text = (
                f"Revision IA{count_note}: {tx_date} {amt}\n"
                f"{desc}\n"
                f"Categoria asignada: {cur_cat}"
            )
            kb = ai_review_initial_keyboard(action.token, cur_cat)
        else:
            proposed = str(item.get("proposed_new") or "").strip()
            hint = f"\n(IA propuso: {proposed})" if proposed else ""
            text = f"Sin categoria{count_note}: {tx_date} {amt}\n{desc}{hint}\nElegi una categoria:"
            kb = ai_review_category_keyboard(action.token, cats)
        sent = await message.reply_text(text, reply_markup=kb)
        rt.pending_store.set_message_id(action.token, sent.message_id)


async def on_ai_review_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_callback(
        update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter
    ):
        return
    query = update.callback_query
    if query is None or not query.data:
        return
    await query.answer()

    parts = query.data.split(":")
    if len(parts) < 3 or parts[0] != "air":
        return
    sub = parts[1]
    token = parts[2]

    chat_id = update.effective_chat.id if update.effective_chat else 0
    user_id = update.effective_user.id if update.effective_user else 0
    msg_id = query.message.message_id if query.message else None

    if sub in {"ok", "skip", "done"}:
        action, err = rt.pending_store.get(
            token, chat_id=chat_id, user_id=user_id, message_id=msg_id, expected_kind="ai_review"
        )
        if action is None:
            await safe_edit_text(query, err)
            return
        rt.pending_store.delete(token)
        desc = str(action.payload.get("description") or "")
        cat = str(action.payload.get("category") or "")
        if sub == "ok":
            await safe_edit_text(query, f"OK: {desc} -> {cat}")
        elif sub == "done":
            await safe_edit_text(query, f"Listo: {desc} -> {cat}")
        else:
            await safe_edit_text(query, f"Omitido: {desc}")
        return

    if sub == "edit":
        action, err = rt.pending_store.get(
            token, chat_id=chat_id, user_id=user_id, message_id=msg_id, expected_kind="ai_review"
        )
        if action is None:
            await safe_edit_text(query, err)
            return
        desc = str(action.payload.get("description") or "")
        cats = list(action.payload.get("categories") or [])
        await safe_edit_text(
            query,
            f"Elegi categoria para '{desc}':",
            reply_markup=ai_review_category_keyboard(token, cats),
        )
        return

    if sub == "set":
        if len(parts) != 4 or not parts[3].isdigit():
            return
        cat_idx = int(parts[3])
        action, err = rt.pending_store.get(
            token, chat_id=chat_id, user_id=user_id, message_id=msg_id, expected_kind="ai_review"
        )
        if action is None:
            await safe_edit_text(query, err)
            return
        cats = list(action.payload.get("categories") or [])
        if not (0 <= cat_idx < len(cats)):
            return
        chosen = cats[cat_idx]
        group_ids = list(action.payload.get("group_ids") or [])
        desc = str(action.payload.get("description") or "")
        norm_key = str(action.payload.get("norm_key") or "")
        sign = int(action.payload.get("sign") or -1)

        action.in_flight = True
        try:
            for gid in group_ids:
                await rt.firefly.update_transaction_category(gid, chosen)
                await asyncio.to_thread(rt.ledger.update_category_by_firefly_id, gid, chosen)
            if norm_key:
                await asyncio.to_thread(
                    rt.ledger.set_cached_merchant_category,
                    norm_key,
                    sign,
                    chosen,
                    source="manual_review",
                )
        except FireflyError as exc:
            action.in_flight = False
            await safe_edit_text(query, sanitize_error(exc, prefix="Error actualizando categoria"))
            return
        action.in_flight = False
        action.payload["category"] = chosen
        await safe_edit_text(
            query,
            f"Actualizado: {desc} -> {chosen} ({len(group_ids)} tx).",
            reply_markup=ai_review_rule_prompt_keyboard(token, cat_idx),
        )
        return

    if sub in {"keeprule", "mkrule"}:
        action, err = rt.pending_store.get(
            token, chat_id=chat_id, user_id=user_id, message_id=msg_id, expected_kind="ai_review"
        )
        if action is None:
            await safe_edit_text(query, err)
            return
        desc = str(action.payload.get("description") or "").strip()
        norm_key = str(action.payload.get("norm_key") or normalize_description(desc))
        sign = int(action.payload.get("sign") or -1)
        cats = list(action.payload.get("categories") or [])
        if sub == "mkrule" and len(parts) == 4 and parts[3].isdigit():
            idx = int(parts[3])
            category = cats[idx] if 0 <= idx < len(cats) else str(action.payload.get("category") or "")
        else:
            category = str(action.payload.get("category") or "")
        keyword = norm_key or desc
        if not keyword or not category:
            rt.pending_store.delete(token)
            await safe_edit_text(query, "No se pudo crear la regla (faltan datos).")
            return
        action.in_flight = True
        try:
            group = await rt.firefly.get_or_create_rule_group(rt.settings.rule_group_title)
            title = f"{keyword} -> {category}"
            existing = await rt.firefly.find_rule_by_title(group["id"], title)
            if not existing:
                await rt.firefly.create_keyword_to_category_rule(group["id"], keyword, category, title=title)
            await asyncio.to_thread(
                rt.ledger.set_cached_merchant_category, keyword, sign, category, source="aprender"
            )
        except FireflyError as exc:
            action.in_flight = False
            await safe_edit_text(query, sanitize_error(exc, prefix="Error creando regla"))
            return
        rt.pending_store.delete(token)
        await safe_edit_text(query, f"Regla guardada: '{keyword}' -> '{category}'.")


async def cmd_categorizar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    if rt.gemini is None:
        await update.message.reply_text("GEMINI_API_KEY no configurada.")
        return
    await update.message.reply_text("Buscando pendientes y corriendo IA...")
    try:
        ai = await categorize_pending_async(rt.firefly, rt.gemini, ledger=rt.ledger)
    except Exception as exc:
        log.exception("Gemini fallo en /categorizar")
        await update.message.reply_text(sanitize_error(exc))
        return
    await send_chunked_pre(update.message, ai.summary())
    if ai.review_items:
        await send_ai_review_prompts(
            rt=rt,
            message=update.message,
            chat_id=update.message.chat_id,
            user_id=update.effective_user.id if update.effective_user else 0,
            review_items=ai.review_items,
        )


async def cmd_aplicar_reglas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    title = rt.settings.rule_group_title
    await update.message.reply_text(
        f"Disparando grupo de reglas '{title}' sobre tx existentes..."
    )
    try:
        group = await rt.firefly.get_or_create_rule_group(title)
        await rt.firefly.trigger_rule_group(group["id"])
    except Exception as exc:
        log.exception("trigger_rule_group fallo")
        await update.message.reply_text(sanitize_error(exc))
        return
    await update.message.reply_text(
        "OK. Reglas reaplicadas. Revisa /categorias y las tx en Firefly."
    )
