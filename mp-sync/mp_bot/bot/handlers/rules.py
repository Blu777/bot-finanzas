"""Firefly III category, rule, and AI categorization commands."""
from __future__ import annotations

import asyncio
import logging

from telegram import Update
from telegram.ext import ContextTypes

from mp_bot.bot.context import get_runtime
from mp_bot.bot.formatting import sanitize_error, send_chunked_pre, send_chunked_text
from mp_bot.bot.security import guard_message
from mp_bot.clients.firefly import FireflyError
from mp_bot.domain.money import normalize_description
from mp_bot.services.categorizer import categorize_pending_async

log = logging.getLogger(__name__)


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
