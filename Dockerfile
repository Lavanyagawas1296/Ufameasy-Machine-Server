# UFAMeasy machine server (API + dashboards + MQTT bridge).
# Runs behind the nginx container; see docker-compose.yml and docs/HANDOVER.md.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UFAM_DATA_DIR=/data

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# The server serves ui/ and customer_ui/ by relative path: WORKDIR must be /app.
COPY alembic.ini ./
COPY migrations ./migrations
COPY server ./server
COPY core ./core
COPY tools ./tools
COPY ui ./ui
COPY customer_ui ./customer_ui
COPY static ./static

RUN useradd --create-home --uid 10001 app \
    && mkdir -p /data \
    && chown app:app /data
USER app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

# One worker only: live state, WebSocket clients and the MQTT subscription
# live in process memory (docs/HANDOVER.md section 2).
# Proxy headers are trusted from anyone because port 8000 is not published:
# only the nginx container can reach it.
CMD ["uvicorn", "server.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*", \
     "--timeout-graceful-shutdown", "10"]
