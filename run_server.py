"""
Cross-platform Uvicorn entrypoint for ClusterPilot.

On Windows (Python 3.11+), forces WindowsSelectorEventLoopPolicy to avoid
ProactorEventLoop (IOCP) `WinError 64` accept-loop failures behind IIS / NAT
reverse proxies that cause intermittent 502 errors.
"""
from __future__ import annotations

import asyncio
import os
import sys

import uvicorn

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


def main() -> None:
    host = os.environ.get("CLUSTERPILOT_HOST", "0.0.0.0").strip() or "0.0.0.0"
    port = int(os.environ.get("CLUSTERPILOT_PORT", "2173"))
    forwarded_allow_ips = os.environ.get("FORWARDED_ALLOW_IPS", "*")

    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        ws_per_message_deflate=False,
        proxy_headers=True,
        forwarded_allow_ips=forwarded_allow_ips,
        timeout_keep_alive=30,
    )


if __name__ == "__main__":
    main()
