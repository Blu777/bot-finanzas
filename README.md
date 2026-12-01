# Bot Finanzas / mp-sync (v2.0)

Bot de Telegram en Python 3.12 (`python-telegram-bot`, `httpx`, `google-genai`) para registrar y controlar finanzas personales en **Firefly III** con respaldo e idempotencia en **SQLite**.

## Novedades v2.0

- **Arquitectura modular limpia (`mp-sync/mp_bot/`)**: separación en `core`, `domain`, `storage`, `parser`, `clients`, `services` y `bot` con inyección de dependencias en `Application.bot_data` y `JobQueue` async (reemplazando hilos daemon manuales).
- **Integridad financiera e idempotencia reforzada**:
  - Cliente HTTP async (`httpx.AsyncClient`) sin reintentos automáticos sobre `POST`.
  - `SyncService` serializado con `asyncio.Lock` y verificación previa por `external_id` tanto en `pending` como en `failed`, recuperando el `firefly_id` real.
  - `/deshacer` interactivo con selección entre últimos 5 movimientos y borrado **Firefly-first** (no borra en SQLite si Firefly falla).
  - Precisión monetaria exacta en centavos enteros con `Decimal` (`ROUND_HALF_UP`).
- **Seguridad y hardening**:
  - Autorización + rate-limit unificado en todos los handlers (incluidos `CallbackQueryHandler`).
  - `PendingStore` vinculado a `token` + `chat_id` + `user_id` + `message_id` + TTL (10 min).
  - Límites de tamaño (10 MB) y filas (5.000) en imports, sanitización de errores y chunking automático (<4096 chars).
  - Contenedor Docker con usuario no-root (`UID/GID 10001`) y `HEALTHCHECK` basado en heartbeat real del `JobQueue`.
- **Nuevas capacidades de producto y UX**:
  - **Edición inline pre-confirmación**: botones para cambiar categoría, cuenta o monto antes de guardar.
  - **Soporte multimodal con Gemini**: notas de voz/audio, fotos de tickets y PDFs de comprobantes/transferencias.
  - **Comandos nuevos**: `/resumen [hoy|semana|mes|YYYY-MM]` y `/cuentas`.
  - **Gestión de cuotas real**: al detectar cuotas (`"heladera 300k en 6 cuotas"`), elegir entre guardar el total hoy o generar las `N` cuotas mensuales exactas en centavos.
  - **Reglas MP externas opcionales**: `MP_RULES_FILE=/data/mp_rules.json` para contactos/comercios personales sin hardcodear PII en el repositorio.

## Estructura

```text
mp-sync/
├── pyproject.toml
├── requirements.txt
├── Dockerfile
├── telegram_bot.py         # Entrypoint principal (soporta --dry-run)
├── import_mp_json.py       # CLI batch para resúmenes JSON de Mercado Pago
├── seed_rules.py           # Seeder de categorías y reglas en Firefly III
├── mp_bot/
│   ├── core/               # Settings y logging
│   ├── domain/             # Dinero en centavos, modelos y cuotas
│   ├── storage/            # Repositorio SQLite y migraciones v1..v9
│   ├── parser/             # Parser rule-based, clasificador MP y pipeline híbrido
│   ├── clients/            # AsyncFireflyClient (httpx) y GeminiClient multimodal
│   ├── services/           # SyncService, importer CSV/JSON y categorizer async
│   └── bot/                # Application factory, seguridad, teclados y handlers
└── tests/                  # Suite pytest + pytest-asyncio
```

## Variables de entorno

| Variable | Requerida | Default | Descripción |
|---|---:|---|---|
| `TELEGRAM_BOT_TOKEN` | Sí | — | Token del bot de Telegram. |
| `TELEGRAM_ALLOWED_CHATS` | Recomendado | `""` | IDs de chat autorizados separados por coma. |
| `FIREFLY_URL` | Sí | — | URL base de Firefly III. |
| `FIREFLY_PERSONAL_TOKEN` | Sí | — | Personal Access Token de Firefly III. |
| `FIREFLY_ASSET_ACCOUNT_ID` | Sí | — | Cuenta asset default en Firefly. |
| `FIREFLY_ASSET_ACCOUNTS` | No | `""` | Aliases: `Efectivo:1,Banco:2,MP:3`. |
| `CURRENCY` | No | `ARS` | Moneda default (`ARS`, `USD`, `EUR`). |
| `RULE_GROUP_TITLE` | No | `mp-bot` | Grupo de reglas en Firefly. |
| `GEMINI_API_KEY` | No | `""` | API key de Gemini (texto, categorización, voz, fotos, PDF). |
| `GEMINI_MODEL` | No | `gemini-2.5-flash-lite` | Modelo Gemini. |
| `LOCAL_LEDGER_CSV` | No | `/data/ledger.sqlite` | Ruta del ledger SQLite (si termina en `.csv`, migra a `.sqlite`). |
| `MP_RULES_FILE` | No | `""` | Ruta opcional a JSON con reglas personales de MP. |
| `SYNC_INTERVAL_SECONDS` | No | `300` | Intervalo de reintento de sync en segundos. |

### Formato de `MP_RULES_FILE` (opcional)

```json
{
  "own_account_patterns": ["tu nombre apellido"],
  "rules": [
    {"patterns": ["alquiler"], "category": "Vivienda", "label": "Alquiler"}
  ]
}
```

## Comandos del bot

```text
/start /help                    ayuda
/version                        versión del bot
/id                             muestra chat_id / user_id
/estado                         salud del bot, Firefly, Gemini y ledger
/saldo [cuenta]                 saldo actual en Firefly III
/cuentas                        aliases configurados y saldos
/resumen [hoy|semana|mes|YYYY-MM] resumen por categoría y moneda
/ultimos [n]                    últimos movimientos del ledger
/buscar <texto>                 busca en ledger/imports
/deshacer                       elige y deshace un movimiento (Firefly-first)
/retry                          reintenta sync pendiente
/categorias                     lista categorías Firefly
/reglas                         lista reglas del bot
/aprender kw => cat             crea regla keyword -> categoría
/borrar_regla <id>              borra regla
/categorizar                    categoriza pendientes con Gemini
/aplicar_reglas                 reaplica reglas en Firefly
```

## Guía de actualización segura en TrueNAS / Docker

1. **Backup del ledger antes de actualizar**:
   ```bash
   cp /mnt/<pool>/mp-bot-data/ledger.sqlite /mnt/<pool>/mp-bot-data/ledger.sqlite.bak.$(date +%Y%m%d)
   ```
2. **Permisos para usuario no-root (`10001:10001`)**:
   ```bash
   chown -R 10001:10001 /mnt/<pool>/mp-bot-data
   ```
3. **Actualizar imagen** en TrueNAS Custom App (`ghcr.io/<owner>/<repo>/mp-bot:latest`). Las migraciones SQLite (hasta `v9`) se aplican automáticamente de forma idempotente al arrancar sin perder datos.
4. **Verificar salud**:
   ```bash
   docker inspect --format='{{.State.Health.Status}}' mp_bot
   docker logs --tail 50 mp_bot
   ```

## Desarrollo local y tests

```bash
cd mp-sync
python -m pip install -e ".[dev]"
ruff check mp_bot tests telegram_bot.py import_mp_json.py seed_rules.py
mypy mp_bot
pytest -v
```

Verificación de arranque en seco (sin red):

```bash
TELEGRAM_BOT_TOKEN=123:test FIREFLY_URL=http://127.0.0.1:8080 \
FIREFLY_PERSONAL_TOKEN=pat FIREFLY_ASSET_ACCOUNT_ID=1 \
LOCAL_LEDGER_CSV=/tmp/dry_run.sqlite \
python telegram_bot.py --dry-run
```
