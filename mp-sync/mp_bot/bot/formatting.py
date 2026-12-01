"""Safe HTML formatting, Telegram 4096-char chunking, and sanitized error messages."""
from __future__ import annotations

import html
from decimal import Decimal, InvalidOperation
from typing import Any

from telegram import Message
from telegram.constants import ParseMode

from mp_bot.clients.firefly import FireflyError
from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.domain.money import cents_to_display, decimal_to_cents

TELEGRAM_MAX_LEN = 4096


def pre(text: str) -> str:
    return f"<pre>{html.escape(text)}</pre>"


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


def format_period_summary(
    label: str,
    start_date: str,
    end_date: str,
    summary_data: dict[str, dict[str, Any]],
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
        lines.append(f"  Gastos operativos:  {cents_to_display(-exp, curr)}")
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
