FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CLUSTERPILOT_HOST=0.0.0.0 \
    CLUSTERPILOT_PORT=2173 \
    CLUSTERPILOT_BASE_PATH=/clusterpliot \
    CLUSTERPILOT_DATA_DIR=/app/data

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN mkdir -p /app/data

VOLUME ["/app/data"]
EXPOSE 2173

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD sh -c 'curl -fsS "http://127.0.0.1:${CLUSTERPILOT_PORT}${CLUSTERPILOT_BASE_PATH}/api/health" >/dev/null || exit 1'

CMD ["sh", "-c", "exec uvicorn app.main:app --host \"${CLUSTERPILOT_HOST}\" --port \"${CLUSTERPILOT_PORT}\" --ws-per-message-deflate false --proxy-headers --forwarded-allow-ips \"*\" --timeout-keep-alive 30"]
