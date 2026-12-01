"""Thin entrypoint for the mp-bot Telegram bot (supports --dry-run without network)."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mp_bot import BOT_VERSION
from mp_bot.bot.app import build_application, run_bot
from mp_bot.bot.formatting import format_balances as _format_balances
from mp_bot.core.logging import configure_logging

__all__ = ["BOT_VERSION", "_format_balances", "build_application", "main"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="mp-bot Telegram Finance Bot")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Valida configuracion, inicializa SQLite y construye handlers sin red.",
    )
    args = parser.parse_args(argv)
    configure_logging()
    return run_bot(dry_run=args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
