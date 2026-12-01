"""Script de carga batch para resumenes JSON de Mercado Pago.

Uso:
  python import_mp_json.py movimientos_mp_noviembre_2026.json
  python import_mp_json.py --local-only --ledger ./data/ledger.sqlite
  python import_mp_json.py --dry-run

Variables de entorno opcionales (para sincronizar tambien con Firefly III):
  FIREFLY_URL, FIREFLY_PERSONAL_TOKEN, FIREFLY_ASSET_ACCOUNT_ID,
  FIREFLY_ASSET_ACCOUNTS, CURRENCY, LOCAL_LEDGER_CSV
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from firefly_client import FireflyClient
from firefly_import import DEFAULT_MP_ACCOUNT, ImportResult, import_mp_json_file
from nl_expense import Ledger, parse_asset_account_map


logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("import_mp_json")

DEFAULT_JSON_NAME = "movimientos_mp_noviembre_2026.json"


def _resolve_json_path(raw_path: str | None) -> Path:
    if raw_path:
        p = Path(raw_path).expanduser()
        if not p.exists():
            raise FileNotFoundError(f"No se encontro el archivo JSON: {p}")
        return p

    candidates = [
        Path.cwd() / DEFAULT_JSON_NAME,
        Path(__file__).resolve().parent / DEFAULT_JSON_NAME,
        Path(__file__).resolve().parent.parent / DEFAULT_JSON_NAME,
        Path.home() / "Downloads" / DEFAULT_JSON_NAME,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise FileNotFoundError(
        f"No se encontro '{DEFAULT_JSON_NAME}'. Pasa la ruta como argumento."
    )


def _build_firefly_client(local_only: bool) -> tuple[FireflyClient | None, int, dict[str, int] | None]:
    if local_only:
        return None, 1, None
    url = os.environ.get("FIREFLY_URL", "").strip()
    token = os.environ.get("FIREFLY_PERSONAL_TOKEN", "").strip()
    raw_asset_id = os.environ.get("FIREFLY_ASSET_ACCOUNT_ID", "").strip()
    if not (url and token and raw_asset_id):
        log.info("Firefly no configurado en entorno; ejecutando ingesta local en Ledger.")
        return None, 1, None
    asset_id = int(raw_asset_id)
    asset_accounts = parse_asset_account_map(
        os.environ.get("FIREFLY_ASSET_ACCOUNTS", ""),
        default_asset_id=asset_id,
    )
    return FireflyClient(url, token), asset_id, asset_accounts


def run_batch_import(
    json_path: str | Path | None = None,
    *,
    ledger_path: str | Path | None = None,
    account: str = DEFAULT_MP_ACCOUNT,
    currency: str | None = None,
    local_only: bool = False,
    dry_run: bool = False,
) -> ImportResult:
    resolved_json = _resolve_json_path(str(json_path) if json_path else None)
    resolved_ledger_path = Path(
        ledger_path or os.environ.get("LOCAL_LEDGER_CSV", "/data/ledger.sqlite")
    )
    resolved_currency = (currency or os.environ.get("CURRENCY", "ARS")).strip().upper()

    client, asset_id, asset_accounts = _build_firefly_client(local_only or dry_run)

    ledger: Ledger | None = None
    if not dry_run or resolved_ledger_path.exists():
        ledger = Ledger(resolved_ledger_path)

    result = import_mp_json_file(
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Importa un resumen JSON de Mercado Pago al Ledger/Firefly del bot."
    )
    parser.add_argument(
        "json_path",
        nargs="?",
        default=None,
        help=f"Ruta al archivo JSON (default: busca {DEFAULT_JSON_NAME})",
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help="Ruta al SQLite/CSV del ledger (default: LOCAL_LEDGER_CSV o /data/ledger.sqlite)",
    )
    parser.add_argument(
        "--account",
        default=DEFAULT_MP_ACCOUNT,
        help=f"Nombre de cuenta origen por defecto (default: {DEFAULT_MP_ACCOUNT!r})",
    )
    parser.add_argument(
        "--currency",
        default=None,
        help="Codigo de moneda fallback (default: CURRENCY o ARS)",
    )
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Ingestar solo en Ledger SQLite local sin llamar a Firefly III",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Simular clasificacion y deduplicacion sin escribir en DB ni Firefly",
    )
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
    except Exception as e:
        log.error("Importacion fallida: %s", e)
        return 1

    print(res.summary())
    return 0 if res.errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
