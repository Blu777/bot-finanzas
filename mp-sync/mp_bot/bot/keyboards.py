"""Inline keyboard builders with compact token-bound callback_data (<=64 bytes)."""
from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from mp_bot.domain.models import LedgerRow, ParsedExpense
from mp_bot.domain.money import cents_to_display


def confirm_expense_keyboard(
    token: str,
    transactions: list[ParsedExpense],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if len(transactions) == 1:
        tx = transactions[0]
        if tx.installment_total > 1 and tx.installment_current == 0:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"Generar {tx.installment_total} cuotas",
                        callback_data=f"nlc:split:{token}",
                    ),
                    InlineKeyboardButton(
                        "Guardar total hoy",
                        callback_data=f"nlc:ok:{token}",
                    ),
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton("Confirmar", callback_data=f"nlc:ok:{token}"),
                    InlineKeyboardButton("Cancelar", callback_data=f"nlc:cancel:{token}"),
                ]
            )
        rows.append(
            [
                InlineKeyboardButton("Categoria", callback_data=f"nlc:ecat:{token}"),
                InlineKeyboardButton("Cuenta", callback_data=f"nlc:eacc:{token}"),
                InlineKeyboardButton("Monto", callback_data=f"nlc:eamt:{token}"),
            ]
        )
        if tx.installment_total > 1 and tx.installment_current == 0:
            rows.append(
                [InlineKeyboardButton("Cancelar", callback_data=f"nlc:cancel:{token}")]
            )
    else:
        rows.append(
            [
                InlineKeyboardButton("Confirmar todos", callback_data=f"nlc:ok:{token}"),
                InlineKeyboardButton("Cancelar", callback_data=f"nlc:cancel:{token}"),
            ]
        )
    return InlineKeyboardMarkup(rows)


def category_picker_keyboard(token: str, categories: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    shown = categories[:16]
    for i in range(0, len(shown), 2):
        row = [
            InlineKeyboardButton(shown[j][:22], callback_data=f"nlc:scat:{token}:{j}")
            for j in range(i, min(i + 2, len(shown)))
        ]
        rows.append(row)
    rows.append(
        [
            InlineKeyboardButton("Sin categoria", callback_data=f"nlc:scat:{token}:-1"),
            InlineKeyboardButton("Volver", callback_data=f"nlc:back:{token}"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def account_picker_keyboard(token: str, aliases: list[str]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    shown = [a for a in aliases if a != "default"][:12]
    for i in range(0, len(shown), 2):
        row = [
            InlineKeyboardButton(shown[j][:22], callback_data=f"nlc:sacc:{token}:{j}")
            for j in range(i, min(i + 2, len(shown)))
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton("Volver", callback_data=f"nlc:back:{token}")])
    return InlineKeyboardMarkup(rows)


def edit_amount_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("Cancelar edicion", callback_data=f"nlc:back:{token}")]]
    )


def new_category_keyboard(token: str, category_name: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"Crear '{category_name[:28]}'",
                    callback_data=f"nlcat:create:{token}",
                )
            ],
            [
                InlineKeyboardButton("Sin categoria", callback_data=f"nlcat:skip:{token}"),
                InlineKeyboardButton("Cancelar", callback_data=f"nlcat:cancel:{token}"),
            ],
        ]
    )


def undo_selector_keyboard(token: str, entries: list[LedgerRow]) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for r in entries:
        amt = cents_to_display(r.amount_cents, r.currency)
        label = f"#{r._row_index} {r.date[5:]} {amt} {r.description[:18]}"
        rows.append(
            [InlineKeyboardButton(label[:60], callback_data=f"undo:pick:{token}:{r._row_index}")]
        )
    rows.append([InlineKeyboardButton("Cancelar", callback_data=f"undo:cancel:{token}")])
    return InlineKeyboardMarkup(rows)


def undo_confirm_keyboard(
    token: str, row_id: int, *, group_count: int = 1
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                f"Si, borrar #{row_id}",
                callback_data=f"undo:ok:{token}:{row_id}",
            ),
            InlineKeyboardButton("Cancelar", callback_data=f"undo:cancel:{token}"),
        ]
    ]
    if group_count > 1:
        rows.insert(
            1,
            [
                InlineKeyboardButton(
                    f"Borrar todas las cuotas ({group_count})",
                    callback_data=f"undo:okgrp:{token}:{row_id}",
                )
            ],
        )
    return InlineKeyboardMarkup(rows)


def ai_review_initial_keyboard(token: str, current_category: str) -> InlineKeyboardMarkup:
    """1-tap review keyboard for an AI-classified merchant."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    f"OK ({current_category[:18]})",
                    callback_data=f"air:ok:{token}",
                ),
                InlineKeyboardButton("Cambiar", callback_data=f"air:edit:{token}"),
            ],
            [
                InlineKeyboardButton("Guardar como regla", callback_data=f"air:keeprule:{token}"),
            ],
        ]
    )


def ai_review_category_keyboard(token: str, categories: list[str]) -> InlineKeyboardMarkup:
    """Category picker for fixing an AI-classified or UNKNOWN merchant in 1 tap."""
    rows: list[list[InlineKeyboardButton]] = []
    shown = categories[:16]
    for i in range(0, len(shown), 2):
        row = [
            InlineKeyboardButton(shown[j][:22], callback_data=f"air:set:{token}:{j}")
            for j in range(i, min(i + 2, len(shown)))
        ]
        rows.append(row)
    rows.append([InlineKeyboardButton("Ignorar", callback_data=f"air:skip:{token}")])
    return InlineKeyboardMarkup(rows)


def ai_review_rule_prompt_keyboard(token: str, cat_idx: int) -> InlineKeyboardMarkup:
    """Offer creating a permanent Firefly rule after a 1-tap category fix."""
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "Recordar siempre (regla Firefly)",
                    callback_data=f"air:mkrule:{token}:{cat_idx}",
                ),
                InlineKeyboardButton("Listo", callback_data=f"air:done:{token}"),
            ]
        ]
    )
