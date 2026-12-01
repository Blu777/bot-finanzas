FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HEARTBEAT_FILE=/tmp/mp_bot_heartbeat

WORKDIR /app

RUN groupadd --gid 10001 appuser && \
    useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser && \
    mkdir -p /data && chown -R appuser:appuser /app /data

COPY requirements.txt pyproject.toml ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=appuser:appuser mp_bot/ ./mp_bot/
COPY --chown=appuser:appuser telegram_bot.py import_mp_json.py seed_rules.py ./
COPY --chown=appuser:appuser config.py firefly_client.py firefly_import.py gemini_categorizer.py gemini_config.py money_utils.py mp_classifier.py nl_expense.py retry_utils.py ./

USER appuser

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD python -c "import os, time; p=os.environ.get('HEARTBEAT_FILE','/tmp/mp_bot_heartbeat'); ts=int(open(p).read().strip()); raise SystemExit(0 if time.time()-ts < 90 else 1)"

CMD ["python", "telegram_bot.py"]
