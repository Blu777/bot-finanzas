"""Application factory with DI in bot_data, JobQueue sync/heartbeat, and graceful shutdown."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from mp_bot.bot.context import RUNTIME_KEY, BotRuntime
from mp_bot.bot.formatting import (
    format_period_summary,
    pre,
    summarize_firefly_transactions,
)
from mp_bot.bot.handlers.commands import (
    cmd_buscar,
    cmd_cuentas,
    cmd_estado,
    cmd_id,
    cmd_resumen,
    cmd_retry,
    cmd_saldo,
    cmd_start,
    cmd_ultimos,
    cmd_version,
)
from mp_bot.bot.handlers.documents import handle_document
from mp_bot.bot.handlers.expenses import handle_other, on_cat_confirm, on_nl_confirm
from mp_bot.bot.handlers.multimodal import handle_photo, handle_voice_or_audio
from mp_bot.bot.handlers.rules import (
    cmd_aplicar_reglas,
    cmd_aprender,
    cmd_borrar_regla,
    cmd_categorias,
    cmd_categorizar,
    cmd_reglas,
    on_ai_review_callback,
)
from mp_bot.bot.handlers.undo import cmd_deshacer, on_undo_callback
from mp_bot.bot.security import PendingStore, RateLimiter
from mp_bot.clients.firefly import AsyncFireflyClient, FireflyError
from mp_bot.clients.gemini import GeminiClient
from mp_bot.core.config import Settings
from mp_bot.core.logging import register_log_secrets
from mp_bot.parser.mp_classifier import load_custom_rules
from mp_bot.services.sync import SyncService
from mp_bot.storage.ledger import Ledger

log = logging.getLogger(__name__)


def _write_heartbeat(path_str: str) -> None:
    try:
        target = Path(path_str)
        tmp = target.with_name(f"{target.name}.tmp")
        tmp.write_text(str(int(time.time())), encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        log.debug("No se pudo escribir heartbeat %s: %s", path_str, exc)


async def _validate_asset_accounts(runtime: BotRuntime) -> None:
    ids = {runtime.settings.asset_id, *runtime.settings.asset_accounts.values()}
    for aid in ids:
        acc = await runtime.firefly.get_account(aid)
        if not acc:
            raise RuntimeError(
                f"Cuenta asset ID {aid} no existe en Firefly. "
                "Revisa FIREFLY_ASSET_ACCOUNT_ID y FIREFLY_ASSET_ACCOUNTS."
            )
        if acc.get("attributes", {}).get("type") != "asset":
            raise RuntimeError(
                f"Cuenta ID {aid} en Firefly es tipo '{acc.get('attributes', {}).get('type')}', "
                "no 'asset'."
            )


async def _job_sync_unsynced(context: ContextTypes.DEFAULT_TYPE) -> None:
    runtime: BotRuntime | None = context.application.bot_data.get(RUNTIME_KEY)
    if runtime is None:
        return
    try:
        stats = await asyncio.to_thread(runtime.ledger.stats)
        if stats["unsynced"] > 0:
            ok, failed = await runtime.sync.retry_sync(limit=20)
            log.info("JobQueue sync completado: %d ok, %d failed", ok, failed)
    except Exception as exc:
        log.error("JobQueue sync fallo: %s", exc)


async def _job_heartbeat(context: ContextTypes.DEFAULT_TYPE) -> None:
    runtime: BotRuntime | None = context.application.bot_data.get(RUNTIME_KEY)
    if runtime is None:
        return
    updater = getattr(context.application, "updater", None)
    if updater is not None and not updater.running:
        log.warning("Polling detenido; omitiendo actualizacion de heartbeat.")
        return
    await asyncio.to_thread(_write_heartbeat, runtime.settings.heartbeat_file)


async def _job_weekly_summary(context: ContextTypes.DEFAULT_TYPE) -> None:
    runtime: BotRuntime | None = context.application.bot_data.get(RUNTIME_KEY)
    if runtime is None or not runtime.settings.allowed_chats:
        return
    today = date.today()
    start_cur = (today - timedelta(days=6)).isoformat()
    end_cur = today.isoformat()
    start_prev = (today - timedelta(days=13)).isoformat()
    end_prev = (today - timedelta(days=7)).isoformat()

    cur_data = None
    prev_data = None
    list_tx_fn = getattr(runtime.firefly, "list_transactions", None)
    if callable(list_tx_fn):
        try:
            cur_txs, prev_txs = await asyncio.gather(
                list_tx_fn(start_cur, end_cur),
                list_tx_fn(start_prev, end_prev),
            )
            cur_data = summarize_firefly_transactions(
                cur_txs, default_currency=runtime.settings.currency
            )
            prev_data = summarize_firefly_transactions(
                prev_txs, default_currency=runtime.settings.currency
            )
        except FireflyError as exc:
            log.warning("Job semanal: Firefly fallo (%s); usando ledger local.", exc)
    if cur_data is None:
        cur_data = await asyncio.to_thread(runtime.ledger.summary_by_period, start_cur, end_cur)
        prev_data = await asyncio.to_thread(runtime.ledger.summary_by_period, start_prev, end_prev)

    text = format_period_summary(
        "semanal automatico",
        start_cur,
        end_cur,
        cur_data,
        prev_summary_data=prev_data,
    )
    for chat_id in sorted(runtime.settings.allowed_chats):
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=pre(text[:3800]),
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            log.warning("No se pudo enviar resumen semanal a chat %s: %s", chat_id, exc)


async def _global_error_handler(
    update: object, context: ContextTypes.DEFAULT_TYPE
) -> None:
    log.exception("Excepcion no controlada en handler Telegram: %s", context.error)
    if isinstance(update, Update) and update.effective_message is not None:
        try:
            await update.effective_message.reply_text(
                "Ocurrio un error inesperado procesando tu solicitud. Revisa los logs del bot."
            )
        except Exception:
            log.debug("No se pudo notificar error global al chat")


def build_application(
    settings: Settings,
    *,
    firefly: AsyncFireflyClient | None = None,
    ledger: Ledger | None = None,
    gemini: GeminiClient | None = None,
    validate_on_init: bool = True,
) -> Application:
    """Build a fully-wired python-telegram-bot Application with DI and lifecycle hooks."""
    register_log_secrets((settings.bot_token, settings.firefly_token, settings.gemini_api_key))
    rules_path = settings.mp_rules_file
    if not rules_path:
        default_rules = Path(settings.local_ledger_csv).parent / "mp_rules.json"
        if default_rules.exists():
            rules_path = str(default_rules)
    if rules_path:
        load_custom_rules(rules_path)

    ff_client = firefly or AsyncFireflyClient(settings.firefly_url, settings.firefly_token)
    ledger_repo = ledger or Ledger(settings.local_ledger_csv)
    gemini_client = (
        gemini
        if gemini is not None
        else (
            GeminiClient(
                settings.gemini_api_key,
                model=settings.gemini_model,
                use_search=settings.gemini_use_search,
            )
            if settings.gemini_api_key
            else None
        )
    )
    sync_service = SyncService(
        ledger=ledger_repo,
        firefly=ff_client,
        asset_id=settings.asset_id,
        asset_accounts=settings.asset_accounts,
        currency=settings.currency,
    )
    runtime = BotRuntime(
        settings=settings,
        firefly=ff_client,
        ledger=ledger_repo,
        sync=sync_service,
        gemini=gemini_client,
        rate_limiter=RateLimiter(),
        pending_store=PendingStore(ttl_seconds=600.0),
    )

    async def post_init(application: Application) -> None:
        if validate_on_init:
            try:
                await _validate_asset_accounts(runtime)
            except FireflyError as exc:
                raise RuntimeError(f"Error validando cuentas Firefly al inicio: {exc}") from exc
        _write_heartbeat(settings.heartbeat_file)
        if application.job_queue is not None:
            application.job_queue.run_repeating(
                _job_sync_unsynced,
                interval=settings.sync_interval_seconds,
                first=min(60, settings.sync_interval_seconds),
                name="background_sync",
            )
            application.job_queue.run_repeating(
                _job_heartbeat,
                interval=15,
                first=5,
                name="health_heartbeat",
            )
            if settings.weekly_summary_enabled and settings.allowed_chats:
                local_tz = datetime.now().astimezone().tzinfo
                application.job_queue.run_daily(
                    _job_weekly_summary,
                    time=dt_time(hour=settings.weekly_summary_hour, minute=0, tzinfo=local_tz),
                    days=(0,),
                    name="weekly_summary",
                )
        log.info(
            "Bot inicializado. Chats autorizados: %s",
            settings.allowed_chats or "(bloqueado - configurar TELEGRAM_ALLOWED_CHATS)",
        )

    async def post_shutdown(application: Application) -> None:
        await runtime.firefly.aclose()
        if runtime.gemini is not None:
            await runtime.gemini.aclose()
        await asyncio.to_thread(runtime.ledger.checkpoint)
        log.info("Clientes cerrados y WAL consolidado (graceful shutdown).")

    app = (
        Application.builder()
        .token(settings.bot_token)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    app.bot_data[RUNTIME_KEY] = runtime

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("id", cmd_id))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("estado", cmd_estado))
    app.add_handler(CommandHandler("saldo", cmd_saldo))
    app.add_handler(CommandHandler("cuentas", cmd_cuentas))
    app.add_handler(CommandHandler("resumen", cmd_resumen))
    app.add_handler(CommandHandler("ultimos", cmd_ultimos))
    app.add_handler(CommandHandler("buscar", cmd_buscar))
    app.add_handler(CommandHandler("retry", cmd_retry))
    app.add_handler(CommandHandler("deshacer", cmd_deshacer))
    app.add_handler(CommandHandler("categorias", cmd_categorias))
    app.add_handler(CommandHandler("reglas", cmd_reglas))
    app.add_handler(CommandHandler("aprender", cmd_aprender))
    app.add_handler(CommandHandler("borrar_regla", cmd_borrar_regla))
    app.add_handler(CommandHandler("categorizar", cmd_categorizar))
    app.add_handler(CommandHandler("aplicar_reglas", cmd_aplicar_reglas))

    app.add_handler(MessageHandler(filters.Document.ALL, handle_document))
    app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, handle_voice_or_audio))
    app.add_handler(MessageHandler(filters.PHOTO, handle_photo))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_other))

    app.add_handler(CallbackQueryHandler(on_nl_confirm, pattern=r"^nlc:"))
    app.add_handler(CallbackQueryHandler(on_cat_confirm, pattern=r"^nlcat:"))
    app.add_handler(CallbackQueryHandler(on_undo_callback, pattern=r"^undo:"))
    app.add_handler(CallbackQueryHandler(on_ai_review_callback, pattern=r"^air:"))
    app.add_error_handler(_global_error_handler)

    return app


def run_bot(*, dry_run: bool = False) -> int:
    settings = Settings.from_env()
    app = build_application(settings, validate_on_init=not dry_run)
    if dry_run:
        runtime: BotRuntime | None = app.bot_data.get(RUNTIME_KEY)
        if runtime is not None:
            async def _close_dry_run() -> None:
                await runtime.firefly.aclose()
                if runtime.gemini is not None:
                    await runtime.gemini.aclose()
                await asyncio.to_thread(runtime.ledger.checkpoint)

            asyncio.run(_close_dry_run())
        log.info(
            "Dry-run OK: settings validados, ledger inicializado en %s, %d handlers registrados.",
            settings.local_ledger_csv,
            len(app.handlers.get(0, [])),
        )
        return 0
    app.run_polling(allowed_updates=Update.ALL_TYPES)
    return 0
