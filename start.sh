#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
PORT="${CLUSTERPILOT_PORT:-2173}"
HOST="${CLUSTERPILOT_HOST:-0.0.0.0}"

if [ ! -d ".venv" ]; then
  echo "[ClusterPilot] Creating virtual environment (.venv)..."
  "$PYTHON_BIN" -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
elif ! .venv/bin/python -c "import uvicorn, fastapi, paramiko" 2>/dev/null; then
  echo "[ClusterPilot] Installing missing dependencies..."
  .venv/bin/pip install -q -r requirements.txt
fi

# 启动服务时不走系统代理，避免本机回环和内网 SSH/API 受代理干扰
unset http_proxy https_proxy HTTP_PROXY HTTPS_PROXY all_proxy ALL_PROXY
export NO_PROXY="127.0.0.1,localhost,::1"
export no_proxy="127.0.0.1,localhost,::1"

BASE_PATH="${CLUSTERPILOT_BASE_PATH:-/clusterpliot}"
echo "[ClusterPilot] Starting Web Console & MCP Server (no-proxy) on http://127.0.0.1:${PORT}${BASE_PATH}/"
echo "[ClusterPilot] MCP Streamable HTTP: http://127.0.0.1:${PORT}${BASE_PATH}/mcp"
echo "[ClusterPilot] MCP Legacy SSE:      http://127.0.0.1:${PORT}${BASE_PATH}/mcp/sse"
exec .venv/bin/uvicorn app.main:app --host "$HOST" --port "$PORT" --ws-per-message-deflate false --proxy-headers --forwarded-allow-ips "*" --timeout-keep-alive 30
