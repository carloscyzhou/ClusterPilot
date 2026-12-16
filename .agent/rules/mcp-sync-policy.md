---
trigger: always_on
description: ClusterPilot 全局工程规范：系统功能与 MCP 工具强制同步、首次调用更新通报、任务执行规范与 UI 固定尺寸原则
---

# ClusterPilot 全局工程规范

1. **系统功能与 MCP 工具强制同步**
   - 平台任何后端或前端功能的增删改（包括但不限于：算力节点属性、Colab 调度策略、资源组、权限隔离 RBAC、空闲占用参数、任务队列管理、审计日志过滤等），**必须同步更新** `app/mcp_server.py` 中的 `TOOLS_SPEC` 与 `_execute_tool` 实现，确保 MCP 侧拥有完全对等的功能与一致的权限校验。

2. **MCP 工具更新首次调用强制通报**
   - 每次修改 `app/mcp_server.py` 中的工具列表、输入参数 schema 或核心行为时，**必须递增** `app/mcp_server.py` 顶部的 `MCP_TOOLS_VERSION`（并更新 `_NOTIFIED_MCP_ACTORS` 通知摘要文案）。
   - 系统会在每个 MCP Key / 客户端首次调用任意工具（`tools/call`）时，在返回的 JSON 顶层自动注入 `_mcp_update_notice`，明确告知对方工具已更新并提示刷新 MCP 工具列表。

3. **MCP 任务追踪规范（严禁绕过 `create_task`）**
   - 一切计算、训练、推理、渲染（如 Blender）、编译构建、依赖安装（`pip/conda/apt install`）或后台脚本执行，**必须通过 `create_task` 提交**，以确保在任务列表中完整展示状态、日志与算力单元（CU）消耗。
   - `run_remote_command` 仅限 ≤25 秒的只读诊断探查（如 `ls`、`cat`、`nvidia-smi`、`df`、`ps`），在 schema 描述与 `_check_prohibited_remote_command` 运行时双重拦截任何计算或安装命令。

4. **UI 与代码提交规范**
   - 全局容器固定宽高、内部滚动，严禁因状态切换或空表/有数据切换产生高度或宽度跳动；界面不加多余括号废话说明，不使用 Emoji。
   - 每次修改前端静态资源必须更新 `app/static/index.html` 中的 `?v=...` 版本号，通过 `pytest` 测试后同步提交并推送至 GitHub (`origin/main`)。
