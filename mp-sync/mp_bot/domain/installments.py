"""Installment (cuotas) detection and exact cent-level monthly expansion."""
from __future__ import annotations

import calendar
import dataclasses
import re
from datetime import date, datetime

from mp_bot.domain.models import ParsedExpense

_INSTALLMENTS_SLASH_RE = re.compile(
    r"\bcuotas?\s+(\d{1,2})\s*/\s*(\d{1,2})\b",
    re.IGNORECASE,
)
_INSTALLMENTS_TOTAL_RE = re.compile(
    r"\b(?:en\s+)?(\d{1,2})\s*cuotas?\b|\ben\s+(\d{1,2})\s*x\b",
    re.IGNORECASE,
)


def detect_installments(text: str) -> tuple[int, int] | None:
    """Return (current, total) if installments are mentioned, else None.

    Examples:
        'heladera 300k en 6 cuotas' -> (0, 6)
        'cuota 2/6 seguro 15000'    -> (2, 6)
    """
    m_slash = _INSTALLMENTS_SLASH_RE.search(text)
    if m_slash:
        cur = int(m_slash.group(1))
        total = int(m_slash.group(2))
        if 1 <= cur <= total <= 60:
            return (cur, total)

    m_total = _INSTALLMENTS_TOTAL_RE.search(text)
    if m_total:
        total = int(m_total.group(1) or m_total.group(2))
        if 2 <= total <= 60:
            return (0, total)
    return None


def _add_months(base: date, months: int) -> date:
    total_months = (base.year * 12 + (base.month - 1)) + months
    year, month_zero = divmod(total_months, 12)
    month = month_zero + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(base.day, last_day))


def expand_installments(
    expense: ParsedExpense,
    total_installments: int,
    *,
    start_installment: int = 1,
) -> list[ParsedExpense]:
    """Split a total purchase into monthly installments with exact cent conservation.

    Any remainder cents are added to the first generated installment so the sum of
    all installments equals expense.amount_cents exactly.
    """
    if start_installment < 1:
        raise ValueError("start_installment debe ser >= 1")
    if total_installments <= 1:
        return [expense]

    sign = -1 if expense.amount_cents < 0 else 1
    total_abs = abs(expense.amount_cents)
    remaining_count = total_installments - start_installment + 1
    if remaining_count <= 0:
        return [expense]

    per_installment, remainder = divmod(total_abs, remaining_count)
    try:
        start_date = datetime.strptime(expense.date[:10], "%Y-%m-%d").date()
    except ValueError:
        start_date = date.today()

    group_id = f"{expense.date}|{expense.description.lower()}|{total_installments}"
    out: list[ParsedExpense] = []
    for offset in range(remaining_count):
        inst_num = start_installment + offset
        cents = (per_installment + (remainder if offset == 0 else 0)) * sign
        inst_date = _add_months(start_date, offset).isoformat()
        clean_desc = re.sub(r"\s*\(Cuota\s+\d+/\d+\)\s*$", "", expense.description).strip()
        out.append(
            dataclasses.replace(
                expense,
                amount_cents=cents,
                date=inst_date,
                description=f"{clean_desc} (Cuota {inst_num}/{total_installments})",
                needs_confirmation=False,
                warnings=[],
                installment_current=inst_num,
                installment_total=total_installments,
                installment_group=group_id,
            )
        )
    return out
