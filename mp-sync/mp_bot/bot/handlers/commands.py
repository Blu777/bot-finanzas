"""Core query, status, balance, account, summary, and retry commands."""
from __future__ import annotations

import asyncio
import calendar
import logging
import re
from datetime import date, timedelta

from telegram import Update
from telegram.ext import ContextTypes

from mp_bot import BOT_VERSION
from mp_bot.bot.context import get_runtime
from mp_bot.bot.formatting import (
    format_balances,
    format_ledger_rows,
    format_period_summary,
    sanitize_error,
    send_chunked_pre,
    send_chunked_text,
    summarize_firefly_transactions,
)
from mp_bot.bot.security import guard_message, is_allowed
from mp_bot.clients.firefly import FireflyError
from mp_bot.core.config import resolve_asset_account_id

log = logging.getLogger(__name__)

HELP_TEXT = (
    "Comandos:\n"
    "  /start /help                       - este mensaje\n"
    "  /version                           - version del bot\n"
    "  /id                                - tu chat_id\n"
    "  /estado                            - salud basica del bot\n"
    "  /saldo [cuenta]                    - saldo actual de tus cuentas en Firefly\n"
    "  /cuentas                           - aliases configurados y saldos Firefly\n"
    "  /resumen [semana|mes|YYYY-MM]      - resumen de gastos por categoria y moneda\n"
    "  /ultimos [n]                       - ultimas entradas del ledger local\n"
    "  /buscar <texto>                    - busca en el ledger local\n"
    "  /deshacer                          - elige y deshace un movimiento reciente\n"
    "  /retry                             - reintenta sync pendiente con Firefly\n"
    "  /categorias                        - lista categorias en Firefly\n"
    "  /reglas                            - lista reglas del bot\n"
    "  /aprender <palabra> => <categoria> - crea regla keyword->categoria\n"
    "  /borrar_regla <id>                 - borra regla por id\n"
    "  /categorizar                       - corre Gemini sobre tx pendientes\n"
    "  /aplicar_reglas                    - reaplica reglas a tx existentes\n"
    "\n"
    "Tambien podes:\n"
    "  - Escribir texto libre: '7000 chino', 'ayer 15 lucas nafta', 'heladera 300k en 6 cuotas'\n"
    "  - Mandar una nota de voz/audio dictando el gasto\n"
    "  - Mandar una foto o PDF de un ticket/comprobante\n"
    "  - Adjuntar un CSV/JSON o pegar un bloque JSON de Mercado Pago para importar"
)


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message:
        await update.message.reply_text(HELP_TEXT)


async def cmd_version(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message:
        await update.message.reply_text(f"mp-sync v{BOT_VERSION}")


async def cmd_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if rt.settings.allowed_chats and not is_allowed(update, rt.settings.allowed_chats):
        log.warning("Chat no autorizado en /id: %s", update.effective_chat.id if update.effective_chat else "?")
        if update.message:
            await update.message.reply_text("Chat no autorizado.")
        return
    chat = update.effective_chat
    user = update.effective_user
    if chat and not rt.rate_limiter.check(chat.id, user.id if user else 0):
        return
    if update.message and chat:
        await update.message.reply_text(
            f"chat_id: {chat.id}\n"
            f"user_id: {user.id if user else 'n/a'}\n"
            f"username: @{user.username if user and user.username else ''}"
        )


async def cmd_estado(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    stats = await asyncio.to_thread(rt.ledger.stats)
    firefly_ok = "OK"
    try:
        await rt.firefly.list_categories()
    except Exception as exc:
        log.warning("Healthcheck Firefly fallo en /estado: %s", exc)
        firefly_ok = "ERROR (ver logs)"

    lines = [
        f"Estado (v{BOT_VERSION}):",
        f"- Firefly: {firefly_ok}",
        f"- Gemini: {'configurado (' + rt.settings.gemini_model + ')' if rt.gemini else 'sin GEMINI_API_KEY'}",
        f"- Ledger: {rt.ledger.path}",
        f"- Entradas totales: {stats['entries']}",
        f"- Pendientes de sync: {stats['unsynced']}",
        f"- Imports registrados: {stats['imports']}",
        f"- Filas de import con error: {stats['import_errors']}",
    ]
    await update.message.reply_text("\n".join(lines))


async def cmd_saldo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    query_account = " ".join(context.args or []).strip()
    try:
        if query_account:
            named_accounts = {k: v for k, v in rt.settings.asset_accounts.items() if k != "default"}
            target_id = resolve_asset_account_id(query_account, named_accounts, default_asset_id=0)
            if target_id > 0:
                acc = await rt.firefly.get_account(target_id)
                accounts = [acc] if acc else []
            else:
                all_accs = await rt.firefly.list_asset_accounts()
                needle = query_account.lower()
                accounts = [
                    a for a in all_accs if needle in (a.get("attributes", {}).get("name") or "").lower()
                ]
            if not accounts:
                await update.message.reply_text(
                    f"No encontre ninguna cuenta que coincida con '{query_account}'."
                )
                return
        else:
            accounts = await rt.firefly.list_asset_accounts()
    except FireflyError as exc:
        log.warning("Error consultando saldo: %s", exc)
        await update.message.reply_text(sanitize_error(exc, prefix="Error consultando saldo"))
        return

    text = format_balances(accounts, default_currency=rt.settings.currency)
    await send_chunked_pre(update.message, text)


async def cmd_cuentas(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    lines = ["Aliases configurados:"]
    for alias, aid in sorted(rt.settings.asset_accounts.items()):
        tag = " (default)" if alias == "default" else ""
        lines.append(f"- {alias} -> Firefly asset #{aid}{tag}")

    try:
        accounts = await rt.firefly.list_asset_accounts()
        lines.append("")
        lines.append(format_balances(accounts, default_currency=rt.settings.currency))
    except FireflyError as exc:
        log.warning("Error listando cuentas Firefly en /cuentas: %s", exc)
        lines.append("")
        lines.append("No se pudieron consultar saldos en Firefly en este momento.")

    await send_chunked_pre(update.message, "\n".join(lines))


def _resolve_period_args(args: list[str], *, today: date | None = None) -> tuple[str, str, str]:
    ref = today or date.today()
    arg = (args[0].strip().lower() if args else "mes")
    if arg in {"semana", "week", "7d"}:
        start = ref - timedelta(days=6)
        return "ultimos 7 dias", start.isoformat(), ref.isoformat()
    if arg in {"mes", "month"}:
        start = ref.replace(day=1)
        return f"mes {ref.strftime('%Y-%m')}", start.isoformat(), ref.isoformat()
    if arg in {"hoy", "today"}:
        iso = ref.isoformat()
        return f"hoy ({iso})", iso, iso
    m = re.fullmatch(r"(\d{4})-(\d{2})", arg)
    if m:
        year, month = int(m.group(1)), int(m.group(2))
        if 1 <= month <= 12:
            last_day = calendar.monthrange(year, month)[1]
            return f"{year:04d}-{month:02d}", f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last_day:02d}"
    raise ValueError("Uso: /resumen [hoy|semana|mes|YYYY-MM]")


async def cmd_resumen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    try:
        label, start_date, end_date = _resolve_period_args(context.args or [])
    except ValueError as exc:
        await update.message.reply_text(str(exc))
        return

    summary_data = None
    list_tx_fn = getattr(rt.firefly, "list_transactions", None)
    if callable(list_tx_fn):
        try:
            ff_txs = await list_tx_fn(start_date, end_date)
            summary_data = summarize_firefly_transactions(
                ff_txs, default_currency=rt.settings.currency
            )
        except FireflyError as exc:
            log.warning("Firefly fallo en /resumen; usando ledger local: %s", exc)
    if summary_data is None:
        summary_data = await asyncio.to_thread(rt.ledger.summary_by_period, start_date, end_date)
    text = format_period_summary(label, start_date, end_date, summary_data)
    await send_chunked_pre(update.message, text)


async def cmd_ultimos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    limit = 5
    if context.args:
        try:
            limit = max(1, min(int(context.args[0]), 50))
        except ValueError:
            await update.message.reply_text("Uso: /ultimos [cantidad]")
            return
    rows = await asyncio.to_thread(rt.ledger.recent_entries, limit)
    await send_chunked_text(update.message, format_ledger_rows(rows))


async def cmd_buscar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    term = " ".join(context.args or []).strip()
    if not term:
        await update.message.reply_text("Uso: /buscar <texto>")
        return
    rows = await asyncio.to_thread(rt.ledger.search_entries, term, 10)
    if len(rows) < 10:
        rows.extend(await asyncio.to_thread(rt.ledger.search_import_rows, term, 10 - len(rows)))
    await send_chunked_text(update.message, format_ledger_rows(rows))


async def cmd_retry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    rt = get_runtime(context)
    if not await guard_message(update, allowed_chats=rt.settings.allowed_chats, rate_limiter=rt.rate_limiter):
        return
    if update.message is None:
        return
    stats = await asyncio.to_thread(rt.ledger.stats)
    total_unsynced = stats["unsynced"]
    if total_unsynced == 0:
        await update.message.reply_text("No hay entradas pendientes de sync con Firefly.")
        return
    batch_size = min(total_unsynced, 50)
    await update.message.reply_text(
        f"Reintentando sync de {batch_size} de {total_unsynced} entrada(s)..."
        if total_unsynced > 50
        else f"Reintentando sync de {batch_size} entrada(s)..."
    )
    ok, failed = await rt.sync.retry_sync(limit=50)
    parts = ["Retry completado:", f"  Sincronizadas: {ok}"]
    if failed:
        parts.append(f"  Fallidas: {failed}")
    remaining = (await asyncio.to_thread(rt.ledger.stats))["unsynced"]
    if remaining > 0:
        parts.append(f"  Restantes pendientes: {remaining} (volve a correr /retry)")
    await asyncio.to_thread(
        rt.ledger.record_operation,
        "retry_sync",
        status="ok" if not failed else "partial",
        message=f"ok={ok} failed={failed}",
        chat_id=update.effective_chat.id if update.effective_chat else None,
        user_id=update.effective_user.id if update.effective_user else None,
        username=(update.effective_user.username or "") if update.effective_user else "",
    )
    await update.message.reply_text("\n".join(parts))
