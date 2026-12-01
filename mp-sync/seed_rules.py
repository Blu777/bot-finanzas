"""Precarga categorias + reglas keyword->categoria comunes para AR en Firefly III."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mp_bot.clients.firefly import AsyncFireflyClient
from mp_bot.core.logging import configure_logging

log = logging.getLogger("seed")

SEED: list[tuple[str, str]] = [
    ("coto", "Supermercado"),
    ("disco", "Supermercado"),
    ("jumbo", "Supermercado"),
    ("vea", "Supermercado"),
    ("dia ", "Supermercado"),
    ("carrefour", "Supermercado"),
    ("changomas", "Supermercado"),
    ("uber", "Transporte"),
    ("cabify", "Transporte"),
    ("didi", "Transporte"),
    ("ypf", "Transporte"),
    ("shell", "Transporte"),
    ("axion", "Transporte"),
    ("sube", "Transporte"),
    ("emova subte", "Transporte"),
    ("rappi", "Delivery"),
    ("pedidos ya", "Delivery"),
    ("pedidosya", "Delivery"),
    ("mercado libre", "Compras online"),
    ("mercadolibre", "Compras online"),
    ("amazon", "Compras online"),
    ("starbucks", "Salidas"),
    ("mcdonalds", "Salidas"),
    ("burger king", "Salidas"),
    ("havanna", "Salidas"),
    ("netflix", "Servicios y Suscripciones"),
    ("spotify", "Servicios y Suscripciones"),
    ("disney", "Servicios y Suscripciones"),
    ("hbo", "Servicios y Suscripciones"),
    ("youtube premium", "Servicios y Suscripciones"),
    ("tuenti", "Servicios y Suscripciones"),
    ("dlocal argentina sa", "Servicios y Suscripciones"),
    ("edesur", "Servicios publicos"),
    ("edenor", "Servicios publicos"),
    ("metrogas", "Servicios publicos"),
    ("aysa", "Servicios publicos"),
    ("personal", "Servicios publicos"),
    ("claro", "Servicios publicos"),
    ("movistar", "Servicios publicos"),
    ("telecentro", "Servicios publicos"),
    ("flow", "Servicios publicos"),
    ("rendimientos", "Rendimientos"),
    ("venta de dolar mep", "Inversiones"),
    ("bull market brokers sa", "Inversiones"),
    ("transferencia recibida", "Ingresos / Reembolsos"),
    ("transferencia enviada", "Transferencias a Terceros"),
    ("dinero reservado", "Reserva / Cuenta Propia"),
    ("dinero retirado", "Reserva / Cuenta Propia"),
    ("farmacity", "Salud y Farmacia"),
    ("osde", "Salud"),
    ("swiss medical", "Salud"),
    ("medife", "Salud"),
    ("udemy", "Educación"),
    ("coursera", "Educación"),
    ("zara", "Ropa"),
    ("adidas", "Ropa"),
    ("nike", "Ropa"),
]


async def _seed_async() -> int:
    base = os.environ["FIREFLY_URL"]
    token = os.environ["FIREFLY_PERSONAL_TOKEN"]
    group_title = os.environ.get("RULE_GROUP_TITLE", "mp-bot")

    client = AsyncFireflyClient(base, token)
    try:
        group = await client.get_or_create_rule_group(group_title)
        gid = group["id"]
        created = skipped = failed = 0
        for kw, cat in SEED:
            title = f"{kw} -> {cat}"
            try:
                await client.get_or_create_category(cat)
                existing = await client.find_rule_by_title(gid, title)
                if existing:
                    skipped += 1
                    continue
                await client.create_keyword_to_category_rule(gid, kw, cat)
                created += 1
            except Exception as exc:
                log.warning("Error regla %s: %s", title, exc)
                failed += 1
        log.info("Hecho. created=%d skipped=%d failed=%d", created, skipped, failed)
        return 0 if failed == 0 else 1
    finally:
        await client.aclose()


def main() -> int:
    configure_logging()
    return asyncio.run(_seed_async())


if __name__ == "__main__":
    raise SystemExit(main())
