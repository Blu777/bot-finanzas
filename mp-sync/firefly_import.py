"""Backward-compatible shim for mp_bot.services.importer."""
from __future__ import annotations

import asyncio
from pathlib import Path

from mp_bot.domain.models import ImportResult
from mp_bot.services.importer import (
    DEFAULT_MP_ACCOUNT,
    import_csv_file_async,
    import_mp_json_file_async,
)


def import_csv_file(csv_path: str | Path, **kwargs) -> ImportResult:
    return asyncio.run(import_csv_file_async(csv_path, **kwargs))


def import_mp_json_file(json_path: str | Path, **kwargs) -> ImportResult:
    return asyncio.run(import_mp_json_file_async(json_path, **kwargs))


__all__ = [
    "DEFAULT_MP_ACCOUNT",
    "ImportResult",
    "import_csv_file",
    "import_csv_file_async",
    "import_mp_json_file",
    "import_mp_json_file_async",
]
