from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("CLUSTERPILOT_DATA_DIR", str(BASE_DIR / "data")))
UPLOAD_DIR = DATA_DIR / "uploads"
DB_PATH = DATA_DIR / "clusterpilot.db"
SECRET_KEY_PATH = DATA_DIR / ".secret.key"

HOST = os.environ.get("CLUSTERPILOT_HOST", "0.0.0.0")
PORT = int(os.environ.get("CLUSTERPILOT_PORT", "2173"))

# Reverse proxy URL prefix (default: /clusterpliot; set to "" for root)
_raw_base = os.environ.get("CLUSTERPILOT_BASE_PATH", "/clusterpliot").strip()
if _raw_base in ("", "/"):
    BASE_PATH = ""
else:
    BASE_PATH = "/" + _raw_base.strip("/")

# Polling & scheduling intervals (seconds)
MONITOR_INTERVAL = int(os.environ.get("CLUSTERPILOT_MONITOR_INTERVAL", "5"))
SCHEDULER_INTERVAL = int(os.environ.get("CLUSTERPILOT_SCHEDULER_INTERVAL", "5"))
SSH_TIMEOUT = int(os.environ.get("CLUSTERPILOT_SSH_TIMEOUT", "10"))

# Optional API key for MCP HTTP/SSE endpoints (empty = open access)
MCP_API_KEY = os.environ.get("CLUSTERPILOT_MCP_API_KEY", "").strip()

# Metrics retention (hours)
METRICS_RETENTION_HOURS = int(os.environ.get("CLUSTERPILOT_METRICS_RETENTION_HOURS", "24"))


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
