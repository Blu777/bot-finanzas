"""Hybrid parsing pipeline: deterministic rules first, Gemini enrichment/fallback second."""
from __future__ import annotations

import dataclasses
import logging
from datetime import date
from typing import Protocol

from mp_bot.domain.models import ParsedExpense, ParseResult
from mp_bot.parser.rules import try_rule_parse_segments

log = logging.getLogger(__name__)


class ExpenseLLMClient(Protocol):
    async def parse_text_expense(
        self,
        text: str,
        *,
        categories: list[str],
        account_aliases: list[str],
        today: date,
        default_currency: str,
    ) -> ParsedExpense: ...


async def parse_expenses_async(
    text: str,
    *,
    llm_client: ExpenseLLMClient | None,
    categories: list[str],
    account_aliases: list[str] | None = None,
    today: date | None = None,
    default_currency: str = "ARS",
) -> ParseResult:
    today = today or date.today()
    aliases = account_aliases or []
    rule_parsed = try_rule_parse_segments(
        text,
        today=today,
        categories=categories,
        account_aliases=aliases,
        default_currency=default_currency,
    )

    if rule_parsed:
        # If single item parsed cleanly except missing category, ask LLM only to enrich
        # while preserving deterministic amount, currency, account, and installment metadata.
        if (
            len(rule_parsed) == 1
            and not rule_parsed[0].needs_confirmation
            and categories
            and not rule_parsed[0].category
            and llm_client is not None
        ):
            base = rule_parsed[0]
            try:
                classify_fn = getattr(llm_client, "classify_expense", None)
                if callable(classify_fn):
                    cat, clean_desc = await classify_fn(base.description, categories=categories)
                    merged = dataclasses.replace(
                        base,
                        category=cat or base.category,
                        description=clean_desc or base.description,
                    )
                else:
                    llm_item = await llm_client.parse_text_expense(
                        text,
                        categories=categories,
                        account_aliases=aliases,
                        today=today,
                        default_currency=base.currency or default_currency,
                    )
                    merged = dataclasses.replace(
                        base,
                        category=llm_item.category or base.category,
                        description=llm_item.description or base.description,
                    )
                return ParseResult([merged], merged.confidence, merged.needs_confirmation, list(merged.warnings))
            except Exception as exc:
                log.warning("Fallback LLM fallo tras rule-parse sin categoria: %s", exc)
                # Fall back to rule-parsed item with confirmation
                base_confirm = dataclasses.replace(base, needs_confirmation=True)
                return ParseResult([base_confirm], base_confirm.confidence, True, list(base_confirm.warnings))

        needs_confirmation = len(rule_parsed) > 1 or any(p.needs_confirmation for p in rule_parsed)
        warnings = [w for p in rule_parsed for w in p.warnings]
        confidence = min(p.confidence for p in rule_parsed)
        return ParseResult(rule_parsed, confidence, needs_confirmation, warnings)

    if llm_client is None:
        return ParseResult([], 0.0, False, errors=["GEMINI_API_KEY no configurada."])

    one = await llm_client.parse_text_expense(
        text,
        categories=categories,
        account_aliases=aliases,
        today=today,
        default_currency=default_currency,
    )
    return ParseResult([one], one.confidence, one.needs_confirmation, list(one.warnings))
