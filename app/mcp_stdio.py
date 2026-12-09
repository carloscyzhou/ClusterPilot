"""
Standalone MCP Stdio Server for ClusterPilot.
Usage:
    CLUSTERPILOT_MCP_KEY=cp_mcp_xxx python3 -m app.mcp_stdio
Configure in Claude Desktop / Cursor / Antigravity MCP settings.
"""
from __future__ import annotations

import json
import os
import sys

from app import database as db
from app.mcp_server import handle_mcp_message


def _resolve_stdio_actor():
    raw_key = os.environ.get("CLUSTERPILOT_MCP_KEY", "").strip()
    if raw_key:
        resolved = db.resolve_mcp_key(raw_key)
        if resolved:
            u = resolved["user"]
            return {
                "user_id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "source": "mcp",
                "mcp_key_name": f"stdio:{resolved['key_name']}",
                "ip_address": "stdio",
            }
    return {
        "user_id": None,
        "username": os.environ.get("USER", "stdio-local"),
        "role": "member",
        "source": "mcp",
        "mcp_key_name": "stdio:local",
        "ip_address": "stdio",
    }


def main() -> None:
    db.init_db()
    actor = _resolve_stdio_actor()
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        resp = handle_mcp_message(payload, actor=actor)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
