"""Safe HTML formatting, Telegram 4096-char chunking, and sanitized error messages."""
from __future__ import annotations

import contextlib
import html
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any

from telegram import CallbackQuery, Message
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest, TelegramError

from mp_bot.clients.firefly import FireflyError
from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.domain.money import cents_to_display, decimal_to_cents

log = logging.getLogger(__name__)
TELEGRAM_MAX_LEN = 4096


def pre(text: str) -> str:
    return f"<pre>{html.escape(text)}</pre>"


def truncate_pre(text: str, *, prefix: str = "", max_total: int = TELEGRAM_MAX_LEN) -> str:
    """Return prefix + <pre>escaped</pre> guaranteed to fit within Telegram's 4096-char limit."""
    budget = max(64, max_total - len(prefix) - len("<pre></pre>"))
    escaped = html.escape(text)
    if len(escaped) <= budget:
        return f"{prefix}<pre>{escaped}</pre>"
    suffix = "\n... (truncado)"
    cut = max(16, budget - len(suffix))
    # Avoid cutting inside an HTML entity like &amp;
    trimmed = escaped[:cut]
    last_amp = trimmed.rfind("&")
    if last_amp != -1 and ";" not in trimmed[last_amp:]:
        trimmed = trimmed[:last_amp]
    return f"{prefix}<pre>{trimmed}{suffix}</pre>"


async def safe_edit_text(
    query: CallbackQuery,
    text: str,
    *,
    parse_mode: ParseMode | str | None = None,
    reply_markup: Any = None,
) -> None:
    """Edit callback message safely, ignoring 'Message is not modified' and expired message errors."""
    bounded = text if len(text) <= TELEGRAM_MAX_LEN else text[: TELEGRAM_MAX_LEN - 16] + "\n... (truncado)"
    try:
        kwargs: dict[str, Any] = {}
        if parse_mode is not None:
            kwargs["parse_mode"] = parse_mode
        if reply_markup is not None:
            kwargs["reply_markup"] = reply_markup
        await query.edit_message_text(bounded, **kwargs)
    except BadRequest as exc:
        msg = str(exc).lower()
        if "message is not modified" in msg:
            return
        log.warning("edit_message_text fallo (%s); fallback a query.answer", exc)
        with contextlib.suppress(TelegramError):
            await query.answer("No se pudo actualizar este mensaje.", show_alert=False)
    except TelegramError as exc:
        log.warning("TelegramError en edit_message_text: %s", exc)


async def safe_chat_action(bot: Any, chat_id: int, action: ChatAction = ChatAction.TYPING) -> None:
    try:
        await bot.send_chat_action(chat_id=chat_id, action=action)
    except TelegramError as exc:
        log.debug("send_chat_action fallo (ignorado): %s", exc)


def code(text: str) -> str:
    return f"<code>{html.escape(text)}</code>"


def sanitize_error(exc: Exception, *, prefix: str = "Error") -> str:
    """Return a user-safe error message without leaking internal URLs, tokens, or stack traces."""
    if isinstance(exc, FireflyError):
        if exc.status_code == 401 or exc.status_code == 403:
            return f"{prefix}: autenticacion rechazada por Firefly III."
        if exc.status_code == 404:
            return f"{prefix}: recurso no encontrado en Firefly III."
        if exc.status_code == 422:
            return f"{prefix}: Firefly III rechazo los datos enviados (422)."
        if exc.status_code and exc.status_code >= 500:
            return f"{prefix}: Firefly III devolvio un error interno ({exc.status_code})."
        return f"{prefix}: no se pudo comunicar con Firefly III. Revisa los logs."
    if isinstance(exc, UnicodeDecodeError):
        return f"{prefix}: no se pudo leer la codificacion del archivo (usa UTF-8 o Latin-1)."
    if isinstance(exc, json.JSONDecodeError):
        return f"{prefix}: el archivo JSON tiene errores de formato."
    if isinstance(exc, ValueError):
        return f"{prefix}: {str(exc)[:240]}"
    return f"{prefix}: ocurrio un error interno. Revisa los logs del bot."


def chunk_lines(text: str, max_chars: int = 3800) -> list[str]:
    if len(text) <= max_chars:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines():
        if len(line) > max_chars:
            if current:
                chunks.append("\n".join(current))
                current = []
                current_len = 0
            for i in range(0, len(line), max_chars):
                chunks.append(line[i : i + max_chars])
            continue
        added = len(line) + (1 if current else 0)
        if current_len + added > max_chars:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += added
    if current:
        chunks.append("\n".join(current))
    return chunks


async def send_chunked_text(message: Message, text: str) -> None:
    for part in chunk_lines(text, max_chars=3900):
        await message.reply_text(part)


async def send_chunked_pre(message: Message, text: str) -> None:
    for part in chunk_lines(text, max_chars=3600):
        await message.reply_text(pre(part), parse_mode=ParseMode.HTML)


def format_ledger_rows(rows: list[LedgerRow]) -> str:
    if not rows:
        return "Sin resultados."
    lines = []
    for r in rows:
        sign = "=>" if r.tx_type == "transferencia" else ("-" if r.amount_cents < 0 else "+")
        cat = r.category or "sin categoria"
        firefly = f" ff#{r.firefly_id}" if r.firefly_id else ""
        amount_display = cents_to_display(abs(r.amount_cents), r.currency)
        lines.append(
            f"#{r._row_index} {r.date} {sign}{amount_display} {r.description} [{cat}]{firefly}"
        )
    return "\n".join(lines)


def format_balances(accounts: list[dict[str, Any]], *, default_currency: str = "ARS") -> str:
    active = [a for a in accounts if a.get("attributes", {}).get("active", True) is not False]
    if not active:
        return "No hay cuentas asset activas en Firefly."

    lines = ["Saldos actuales:"]
    totals_by_currency: dict[str, int] = {}
    counts_by_currency: dict[str, int] = {}

    for acc in active:
        attrs = acc.get("attributes") or {}
        name = (attrs.get("name") or f"Cuenta #{acc.get('id', '?')}").strip()
        curr = (attrs.get("currency_code") or default_currency or "ARS").strip().upper()
        raw_bal = attrs.get("current_balance", "0")
        try:
            cents = decimal_to_cents(Decimal(str(raw_bal)))
        except (InvalidOperation, ValueError, TypeError):
            cents = 0
        lines.append(f"- {name}: {cents_to_display(cents, curr)}")
        totals_by_currency[curr] = totals_by_currency.get(curr, 0) + cents
        counts_by_currency[curr] = counts_by_currency.get(curr, 0) + 1

    if any(c > 1 for c in counts_by_currency.values()) or len(totals_by_currency) > 1:
        lines.append("")
        for curr in sorted(totals_by_currency):
            lines.append(f"Total {curr}: {cents_to_display(totals_by_currency[curr], curr)}")
    return "\n".join(lines)


def format_parse_preview(transactions: list[ParsedExpense], warnings: list[str]) -> str:
    lines: list[str] = []
    for i, item in enumerate(transactions, 1):
        direction = (
            "=>"
            if item.tx_type == "transferencia"
            else ("+" if item.amount_cents > 0 else "-")
        )
        cat = item.category or "(sin categoria)"
        accounts = f" | {item.account}" if item.account else ""
        if item.account_dest:
            accounts += f" => {item.account_dest}"
        amount_display = cents_to_display(abs(item.amount_cents), item.currency)
        inst_note = ""
        if item.installment_total > 1:
            inst_note = (
                f" [cuota {item.installment_current}/{item.installment_total}]"
                if item.installment_current > 0
                else f" [{item.installment_total} cuotas]"
            )
        lines.append(
            f"{i}. {item.date} {direction}{amount_display} {item.description} [{cat}]{accounts}{inst_note}"
        )
        for warning in item.warnings:
            lines.append(f"   ! {warning}")
    seen = {w for tx in transactions for w in tx.warnings}
    for warning in warnings:
        if warning not in seen:
            lines.append(f"! {warning}")
    return "\n".join(lines)


_NON_OPERATIVE_CATEGORIES = frozenset(
    {"movimientos internos", "inversiones", "reserva / cuenta propia"}
)


def summarize_firefly_transactions(
    txs: list[dict[str, Any]],
    *,
    default_currency: str = "ARS",
) -> dict[str, dict[str, Any]]:
    """Aggregate Firefly III API transaction items into the same structure as Ledger.summary_by_period."""
    by_currency: dict[str, dict[str, Any]] = {}
    for item in txs:
        for j in item.get("attributes", {}).get("transactions", []):
            curr = str(j.get("currency_code") or default_currency or "ARS").strip().upper()
            tx_type = str(j.get("type") or "").strip().lower()
            try:
                abs_cents = decimal_to_cents(abs(Decimal(str(j.get("amount") or "0"))))
            except (InvalidOperation, ValueError, TypeError):
                continue
            if abs_cents == 0:
                continue
            tags = {str(t).strip().lower() for t in (j.get("tags") or [])}
            cat = str(j.get("category_name") or "").strip()
            is_non_op = (
                tx_type == "transfer"
                or "no-operativo" in tags
                or cat.lower() in _NON_OPERATIVE_CATEGORIES
            )
            bucket = by_currency.setdefault(
                curr,
                {
                    "expenses_cents": 0,
                    "income_cents": 0,
                    "non_operative_cents": 0,
                    "by_category": {},
                    "count": 0,
                },
            )
            bucket["count"] += 1
            if is_non_op:
                if tx_type == "withdrawal":
                    bucket["non_operative_cents"] += abs_cents
                elif tx_type == "deposit":
                    bucket["income_cents"] += abs_cents
                continue
            if tx_type == "withdrawal":
                bucket["expenses_cents"] += abs_cents
                cat_label = cat or "Sin categoria"
                bucket["by_category"][cat_label] = bucket["by_category"].get(cat_label, 0) + abs_cents
            elif tx_type == "deposit":
                bucket["income_cents"] += abs_cents
    return by_currency


def format_period_summary(
    label: str,
    start_date: str,
    end_date: str,
    summary_data: dict[str, dict[str, Any]],
    *,
    prev_summary_data: dict[str, dict[str, Any]] | None = None,
) -> str:
    lines = [f"Resumen {label} ({start_date} a {end_date})"]
    if not summary_data:
        lines.append("Sin movimientos registrados en este periodo.")
        return "\n".join(lines)

    for curr in sorted(summary_data):
        bucket = summary_data[curr]
        exp = int(bucket["expenses_cents"])
        inc = int(bucket["income_cents"])
        non_op = int(bucket["non_operative_cents"])
        net = inc - exp
        lines.append("")
        lines.append(f"=== {curr} ({bucket['count']} movs) ===")
        delta_note = ""
        if prev_summary_data and curr in prev_summary_data:
            prev_exp = int(prev_summary_data[curr].get("expenses_cents") or 0)
            if prev_exp > 0:
                diff_pct = ((exp - prev_exp) * 100.0) / prev_exp
                sign = "+" if diff_pct >= 0 else ""
                delta_note = f" ({sign}{diff_pct:.0f}% vs anterior)"
        lines.append(f"  Gastos operativos:  {cents_to_display(-exp, curr)}{delta_note}")
        lines.append(f"  Ingresos:           {cents_to_display(inc, curr)}")
        lines.append(f"  Balance operativo:  {cents_to_display(net, curr)}")
        if non_op > 0:
            lines.append(f"  No operativos/inv.: {cents_to_display(-non_op, curr)}")
        by_cat: dict[str, int] = bucket["by_category"]
        if by_cat:
            lines.append("  Por categoria:")
            for cat, cat_cents in sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True):
                pct = (cat_cents * 100.0 / exp) if exp > 0 else 0.0
                lines.append(f"   - {cat}: {cents_to_display(cat_cents, curr)} ({pct:.1f}%)")
    return "\n".join(lines)
