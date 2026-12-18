"""Domain models for parsed expenses, ledger rows, imports, and pending bot actions."""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from mp_bot.domain.money import cents_to_display, decimal_to_cents


@dataclass
class ParsedExpense:
    amount_cents: int  # Signed integer cents (negative = gasto, positive = ingreso/transferencia)
    description: str
    category: str  # "" if unknown
    date: str  # YYYY-MM-DD
    account: str = ""
    account_dest: str = ""
    tx_type: str = "gasto"
    currency: str = "ARS"
    confidence: float = 1.0
    needs_confirmation: bool = False
    warnings: list[str] = field(default_factory=list)
    installment_current: int = 0  # 0 if not a specific installment, >0 for cuota X/N
    installment_total: int = 0  # >1 if installments detected
    installment_group: str = ""

    @property
    def amount(self) -> float:
        """Legacy float accessor for display/backward compatibility only."""
        return self.amount_cents / 100.0

    @classmethod
    def from_float(cls, amount_float: float, **kwargs: Any) -> ParsedExpense:
        return cls(amount_cents=decimal_to_cents(Decimal(str(amount_float))), **kwargs)


@dataclass
class ParseResult:
    transactions: list[ParsedExpense] = field(default_factory=list)
    confidence: float = 0.0
    needs_confirmation: bool = False
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class LedgerRow:
    date: str
    description: str
    amount_cents: int
    category: str = ""
    account: str = ""
    account_dest: str = ""
    tx_type: str = "gasto"
    currency: str = "ARS"
    source: str = "bot"
    firefly_id: str = ""
    _row_index: int = -1
    tx_fingerprint: str = ""
    idempotency_key: str = ""
    sync_status: str = "pending"  # "pending" | "synced" | "failed" | "local_only"
    operation_id: str = ""
    tipo_flujo: str = ""
    etiqueta_normalizada: str = ""
    es_gasto_operativo: bool = True
    saldo_posterior_cents: int | None = None
    installment_group: str = ""
    installment_current: int = 0
    installment_total: int = 0

    @property
    def amount(self) -> float:
        return self.amount_cents / 100.0

    @property
    def amount_display(self) -> str:
        return cents_to_display(self.amount_cents, self.currency)


@dataclass
class ImportBatch:
    id: int
    filename: str


@dataclass
class ImportResult:
    total: int = 0
    created: int = 0
    skipped: int = 0
    errors: int = 0
    local_only: int = 0
    error_details: list[str] = field(default_factory=list)
    skipped_details: list[str] = field(default_factory=list)
    by_tipo_flujo: dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        lines = [
            f"Total filas: {self.total}",
            f"Creadas:     {self.created}",
            f"Ya existian: {self.skipped}",
            f"Errores:     {self.errors}",
        ]
        if self.local_only:
            lines.append(f"Solo local:  {self.local_only}")
        if self.by_tipo_flujo:
            lines.append("")
            lines.append("Por tipo_flujo:")
            for k in sorted(self.by_tipo_flujo):
                lines.append(f"  - {k}: {self.by_tipo_flujo[k]}")
        if self.skipped_details:
            lines.append("")
            lines.append("Duplicados omitidos:")
            lines.extend(f"- {s}" for s in self.skipped_details[:8])
            if len(self.skipped_details) > 8:
                lines.append(f"... y {len(self.skipped_details) - 8} mas")
        if self.error_details:
            lines.append("")
            lines.append("Errores:")
            lines.extend(f"- {e}" for e in self.error_details[:5])
            if len(self.error_details) > 5:
                lines.append(f"... y {len(self.error_details) - 5} mas")
        return "\n".join(lines)


@dataclass
class RecordResult:
    action: str  # "created" | "created_pending" | "synced_from_csv" | "already_synced" | "sync_failed" | "noop"
    row: LedgerRow
    message: str = ""

    def summary(self) -> str:
        r = self.row
        if r.tx_type == "transferencia":
            sign = "=>"
        else:
            sign = "-" if r.amount_cents < 0 else "+"
        cat = r.category or "(sin categoria)"
        account = f"  cuenta={r.account}" if r.account else ""
        if r.account_dest:
            account += f" => {r.account_dest}"
        amount_display = cents_to_display(abs(r.amount_cents), r.currency)
        return (
            f"[{self.action}] {r.date}  {sign}{amount_display}  "
            f"{r.description}  [{cat}]"
            + account
            + (f"  firefly#{r.firefly_id}" if r.firefly_id else "")
            + (f"\n{self.message}" if self.message else "")
        )


@dataclass
class PendingAction:
    token: str
    kind: str  # "nl_confirm" | "nl_cat" | "undo_select"
    chat_id: int
    user_id: int
    message_id: int
    created_at: float
    payload: dict[str, Any]
    editing_field: str = ""  # "" | "amount"
    in_flight: bool = False
