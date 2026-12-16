# ClusterPilot Project Rules (AGENTS.md)

All contributors and AI coding agents working on this repository MUST follow `.agent/rules/mcp-sync-policy.md`:

1. **Mandatory MCP Synchronization**: Every feature or RBAC change in `app/main.py`, `app/database.py`, `app/scheduler.py`, or the Web UI MUST be synchronously reflected in `app/mcp_server.py` (`TOOLS_SPEC` and `_execute_tool`).
2. **Mandatory First-Call Update Broadcast**: Whenever `app/mcp_server.py` tools, schemas, or behaviors change, bump `MCP_TOOLS_VERSION` and update the `_mcp_update_notice` summary so every MCP client is notified on its first `tools/call` to refresh its tool definitions.
3. **Workload Tracking Guardrail**: All compute, training, rendering, environment installation, and build tasks MUST go through `create_task`. `run_remote_command` is strictly capped to ≤25s read-only diagnostics and enforces `_check_prohibited_remote_command`.
4. **UI & Git Hygiene**: Keep container heights/widths fixed (zero layout jitter), avoid parenthetical fluff or emojis in UI labels, bump `?v=...` in `app/static/index.html` on CSS/JS changes, run `pytest -v`, and push all updates to `origin/main` with clear commit messages.
