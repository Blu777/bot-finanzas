"""CLI batch importer for Mercado Pago JSON summaries."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mp_bot.clients.firefly import AsyncFireflyClient
from mp_bot.core.config import parse_asset_account_map
from mp_bot.core.logging import configure_logging
from mp_bot.domain.models import ImportResult
from mp_bot.parser.mp_classifier import load_custom_rules
from mp_bot.services.importer import DEFAULT_MP_ACCOUNT, import_mp_json_file_async
from mp_bot.storage.ledger import Ledger

log = logging.getLogger("import_mp_json")
DEFAULT_JSON_NAME = "movimientos_mp_noviembre_2026.json"


def _resolve_json_path(raw_path: str | None) -> Path:
    if raw_path:
        p = Path(raw_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"No se encontro el archivo JSON: {p}")
        return p
    for candidate in (
        Path.cwd() / DEFAULT_JSON_NAME,
        Path(__file__).resolve().parent / DEFAULT_JSON_NAME,
        Path(__file__).resolve().parent.parent / DEFAULT_JSON_NAME,
        Path.home() / "Downloads" / DEFAULT_JSON_NAME,
    ):
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"No se encontro '{DEFAULT_JSON_NAME}'. Pasa la ruta como argumento.")


async def _run_batch_async(
    json_path: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    account: str = DEFAULT_MP_ACCOUNT,
    currency: str | None = None,
    local_only: bool = False,
    dry_run: bool = False,
) -> ImportResult:
    rules_file = os.environ.get("MP_RULES_FILE", "").strip()
    if rules_file:
        load_custom_rules(rules_file)

    resolved_json = _resolve_json_path(str(json_path) if json_path else None)
    resolved_ledger_path = Path(
        ledger_path or os.environ.get("LOCAL_LEDGER_CSV", "/data/ledger.sqlite")
    )
    resolved_currency = (currency or os.environ.get("CURRENCY", "ARS")).strip().upper()

    client: AsyncFireflyClient | None = None
    asset_id = 1
    asset_accounts: dict[str, int] | None = None
    if not (local_only or dry_run):
        url = os.environ.get("FIREFLY_URL", "").strip()
        token = os.environ.get("FIREFLY_PERSONAL_TOKEN", "").strip()
        raw_asset_id = os.environ.get("FIREFLY_ASSET_ACCOUNT_ID", "").strip()
        if url and token and raw_asset_id:
            asset_id = int(raw_asset_id)
            asset_accounts = parse_asset_account_map(
                os.environ.get("FIREFLY_ASSET_ACCOUNTS", ""),
                default_asset_id=asset_id,
            )
            client = AsyncFireflyClient(url, token)

    ledger: Ledger | None = None
    if not dry_run or await asyncio.to_thread(resolved_ledger_path.exists):
        ledger = Ledger(resolved_ledger_path)

    try:
        result = await import_mp_json_file_async(
            resolved_json,
            client=client,
            asset_id=asset_id,
            asset_accounts=asset_accounts,
            currency=resolved_currency,
            ledger=ledger,
            default_account=account,
            dry_run=dry_run,
        )
        if ledger is not None and not dry_run:
            ledger.record_operation(
                "import_mp_json_batch",
                external_id=resolved_json.name,
                status="ok" if result.errors == 0 else "partial",
                message=result.summary(),
            )
        return result
    finally:
        if client is not None:
            await client.aclose()


def run_batch_import(
    json_path: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    account: str = DEFAULT_MP_ACCOUNT,
    currency: str | None = None,
    local_only: bool = False,
    dry_run: bool = False,
) -> ImportResult:
    return asyncio.run(
        _run_batch_async(
            json_path,
            ledger_path=ledger_path,
            account=account,
            currency=currency,
            local_only=local_only,
            dry_run=dry_run,
        )
    )


def main(argv: list[str] | None = None) -> int:
    configure_logging()
    parser = argparse.ArgumentParser(
        description="Importa un resumen JSON de Mercado Pago al Ledger/Firefly del bot."
    )
    parser.add_argument("json_path", nargs="?", default=None)
    parser.add_argument("--ledger", default=None)
    parser.add_argument("--account", default=DEFAULT_MP_ACCOUNT)
    parser.add_argument("--currency", default=None)
    parser.add_argument("--local-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        res = run_batch_import(
            args.json_path,
            ledger_path=args.ledger,
            account=args.account,
            currency=args.currency,
            local_only=args.local_only,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        log.error("Importacion fallida: %s", exc)
        return 1
    print(res.summary())
    return 0 if res.errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
