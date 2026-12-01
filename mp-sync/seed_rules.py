"""Precarga categorias + reglas de keyword->categoria comunes para AR.

Uso:
  FIREFLY_URL=... FIREFLY_PERSONAL_TOKEN=... python seed_rules.py
"""
from __future__ import annotations

import logging
import os

from firefly_client import FireflyClient


logging.basicConfig(
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("seed")


# (palabra_clave, Categoria)
SEED: list[tuple[str, str]] = [
    # Supermercado
    ("coto", "Supermercado"),
    ("disco", "Supermercado"),
    ("jumbo", "Supermercado"),
    ("vea", "Supermercado"),
    ("dia ", "Supermercado"),
    ("walmart", "Supermercado"),
    ("chango mas", "Supermercado"),
    ("changomas", "Supermercado"),
    # Transporte
    ("uber", "Transporte"),
    ("cabify", "Transporte"),
    ("didi", "Transporte"),
    ("ypf", "Transporte"),
    ("shell", "Transporte"),
    ("axion", "Transporte"),
    # Delivery
    ("rappi", "Delivery"),
    ("pedidos ya", "Delivery"),
    ("pedidosya", "Delivery"),
    ("glovo", "Delivery"),
    # Compras online
    ("mercado libre", "Compras online"),
    ("mercadolibre", "Compras online"),
    ("amazon", "Compras online"),
    ("aliexpress", "Compras online"),
    # Comida fuera
    ("starbucks", "Salidas"),
    ("mcdonalds", "Salidas"),
    ("burger king", "Salidas"),
    ("dean and dennys", "Salidas"),
    ("stop and coffee", "Salidas"),
    ("havanna", "Salidas"),
    # Comida trabajo
    ("hestia", "Comida Trabajo"),
    ("toldito", "Comida Trabajo"),
    # Servicios / suscripciones
    ("netflix", "Servicios y Suscripciones"),
    ("spotify", "Servicios y Suscripciones"),
    ("disney", "Servicios y Suscripciones"),
    ("hbo", "Servicios y Suscripciones"),
    ("youtube premium", "Servicios y Suscripciones"),
    ("tuenti", "Servicios y Suscripciones"),
    ("dlocal argentina sa", "Servicios y Suscripciones"),
    # Servicios publicos
    ("edesur", "Servicios publicos"),
    ("edenor", "Servicios publicos"),
    ("metrogas", "Servicios publicos"),
    ("aysa", "Servicios publicos"),
    ("aguas argentinas", "Servicios publicos"),
    ("personal", "Servicios publicos"),
    ("claro", "Servicios publicos"),
    ("movistar", "Servicios publicos"),
    ("telecentro", "Servicios publicos"),
    ("flow", "Servicios publicos"),
    # Inversiones y rendimientos
    ("rendimientos", "Rendimientos"),
    ("rendimiento", "Rendimientos"),
    ("venta de dólar mep", "Inversiones"),
    ("venta de dolar mep", "Inversiones"),
    # Transferencias P2P (fallback; los overrides especificos van despues)
    ("transferencia recibida", "Ingresos / Reembolsos"),
    ("transferencia enviada", "Transferencias a Terceros"),
    # Pagos / creditos
    ("creditos de mercado pago", "Prestamos"),
    ("pago de cuota", "Prestamos"),
    # Movimientos internos MP (saldo reservado <-> disponible)
    ("dinero reservado pc", "Reserva / Cuenta Propia"),
    ("dinero retirado pc", "Reserva / Cuenta Propia"),
    ("dinero reservado", "Reserva / Cuenta Propia"),
    ("dinero retirado", "Reserva / Cuenta Propia"),
    ("dinero devuelto", "Reserva / Cuenta Propia"),
    ("dinero disponible", "Reserva / Cuenta Propia"),
    # Regalos
    ("regalo", "Regalos"),
    ("flores", "Regalos"),
    # Salud y Farmacia
    ("farmacity", "Salud y Farmacia"),
    ("prepaga", "Salud"),
    ("obra social", "Salud"),
    ("osde", "Salud"),
    ("swiss medical", "Salud"),
    ("medife", "Salud"),
    # Educacion
    ("udemy", "Educación"),
    ("coursera", "Educación"),
    # Ropa
    ("zara", "Ropa"),
    ("adidas", "Ropa"),
    ("nike", "Ropa"),
    # Overrides deterministicos de comercios, contactos y flujos no operativos
    # (deben ir DESPUES de "transferencia ..." para sobreescribir el fallback P2P).
    ("bull market brokers sa", "Inversiones"),
    ("tiago natale", "Reserva / Cuenta Propia"),
    ("natale tiago", "Reserva / Cuenta Propia"),
    ("tiago, natale", "Reserva / Cuenta Propia"),
    ("pulvirenti tina", "Vivienda"),
    ("pablo hugo rinaldi", "Música"),
    ("hector emilio velandia mendoza", "Música"),
    ("pablo gabriel goldberg", "Entrenamiento y Deporte"),
    ("el mirador padel", "Entrenamiento y Deporte"),
    ("ruizyroca", "Perfumería y Cuidado Personal"),
    ("paloma", "Alimentos y Almacén"),
    ("mv pasteleria", "Alimentos y Gastronomía"),
    ("rincón natural", "Alimentos y Almacén"),
    ("rincon natural", "Alimentos y Almacén"),
    ("supermercado", "Alimentos y Almacén"),
    ("carrefour", "Alimentos y Almacén"),
    ("dall italia", "Alimentos y Gastronomía"),
    ("portico heladeria", "Alimentos y Gastronomía"),
    ("sube", "Transporte"),
    ("emova subte", "Transporte"),
    ("ns-medrano", "Comercios y Varios"),
]


def main() -> int:
    base = os.environ["FIREFLY_URL"]
    token = os.environ["FIREFLY_PERSONAL_TOKEN"]
    group_title = os.environ.get("RULE_GROUP_TITLE", "mp-bot")

    c = FireflyClient(base, token)
    log.info("Asegurando rule group '%s'", group_title)
    group = c.get_or_create_rule_group(group_title)
    gid = group["id"]

    log.info("Cargando %d reglas...", len(SEED))
    created = skipped = failed = 0
    for kw, cat in SEED:
        title = f"{kw} -> {cat}"
        try:
            c.get_or_create_category(cat)
            existing = c.find_rule_by_title(gid, title)
            if existing:
                log.info("  . exists  %s", title)
                skipped += 1
                continue
            c.create_keyword_to_category_rule(gid, kw, cat)
            log.info("  + created %s", title)
            created += 1
        except Exception as e:
            log.warning("  x error   %s : %s", title, e)
            failed += 1

    log.info("Hecho. created=%d skipped=%d failed=%d", created, skipped, failed)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
