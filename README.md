# ClusterPilot — 多服务器训练任务管理平台

一个轻量、零前端构建依赖的多服务器 GPU/CPU 训练任务管理控制台与 **MCP（Model Context Protocol）** 服务，支持通过 **SSH 密码（及可选 HTTP / SOCKS5 代理）** 集中纳管多台客机、实时监控硬件资源、到期时间感知智能调度、零依赖空闲资源占用保活、断连自动恢复的 Web SSH 终端，以及多用户共享资源与全链路操作审计。

## 核心功能

- **多客机 SSH 纳管、代理管理 & 到期释放时间管理**
  - 密码与代理凭证均使用 Fernet 对称加密存储于本地 SQLite；支持粘贴 `ssh user@host -p 6988` 一键自动解析，支持同 IP 多客机跳板机指纹自动更新。
  - 支持独立管理命名网络代理（HTTP CONNECT / SOCKS5，含加密账号密码认证与连通性测试），每台客机可按需选择直连或走指定代理。
  - 支持客机 **到期释放时间** 与 **安全缓冲时间**，到期后自动停止空闲占用程序且不再分配新任务；支持拖拽排序并同步至全站视图。
- **系统级多客机智能调度 & 训练任务全生命周期**
  - 自动采集各客机 CPU、内存、磁盘、多卡/异构 NVIDIA GPU（型号、算力、显存、温度、功耗）及完整进程树归属标识。
  - **智能调度算法**：无手动并发上限，基于 GPU Bin-Packing 防碎片、Best-Fit 显存匹配、到期时间 Best-Fit、Aging 防饥饿与 EASY Backfilling 回填；自动识别启动命令中的多卡参数并给出不可满足诊断。
  - 支持代码包上传（`.py` / `.sh` / `.zip` / `.tar.gz` / `.tgz`）、多行 Shell 语法高亮编辑器、批量 `.env`/JSON 环境变量导入、任务独立后台 `nohup setsid` 运行（服务重启或 SSH 短连不中断任务）、实时预计剩余/超时倒计时与结果输出查看。
- **零依赖空闲自动占用保活（防低利用率回收）**
  - 纯 Python `ctypes` + `libcuda.so.1` + 内嵌 PTX Kernel（`occupy_worker.py`），无需 PyTorch/CUDA Toolkit/外网；支持热更新配置、多卡自适应分配与断连期间自主显存/内存水位退让保护。
- **持久会话 Web SSH 终端（断连自动恢复）**
  - 支持多标签后台保活与 WebSocket / HTTPS 代理双传输通道；通过客机端零依赖纯 Python 持久 PTY 守护（`pty_daemon.py`，无需 `tmux`/`screen`），断连或服务重启后自动原地重连并接回同一个 shell 现场。
- **多用户共享资源、个人 MCP Key 与内置 MCP 服务（17 个工具）**
  - 同时支持 **Streamable HTTP**（`POST /clusterpliot/mcp`）、**Legacy SSE**（`GET /clusterpliot/mcp/sse`）和 **本地 Stdio**（`python3 -m app.mcp_stdio`）。
  - 涵盖集群监控、客机与占用管理、任务调度控制、远程文件直读（支持 `text` / `base64` / `gzip_base64` 压缩 + `sha256` 校验）以及轻量只读/短命令执行（`run_remote_command`，不污染训练任务列表，全部记入审计日志）。

---

## 快速部署

### 方式一：Docker Compose 一键部署（推荐）

```bash
docker compose up -d --build
```

默认监听 `0.0.0.0:2173`，访问地址：`http://127.0.0.1:2173/clusterpliot/`  
默认初始管理员账号：`admin / admin123`（可通过环境变量 `CLUSTERPILOT_ADMIN_USER` / `CLUSTERPILOT_ADMIN_PASSWORD` 修改）。  
数据持久化在宿主机 `./data` 目录中（包含 SQLite 数据库、加密密钥与上传的代码包）。

如需直接挂在根路径 `/`（不带 `/clusterpliot` 前缀），在启动前设置：

```bash
CLUSTERPILOT_BASE_PATH="" docker compose up -d --build
```

### 方式二：本地 Python 直接启动（无需 Node.js）

```bash
chmod +x start.sh
./start.sh
```

启动后访问：`http://127.0.0.1:2173/clusterpliot/`

---

## MCP 接入配置

### 1. Streamable HTTP（随 Web 服务自动启动，推荐）

在 Web 控制台「MCP 与密钥」页面为当前用户创建个人 MCP Key（`cp_mcp_...`），然后配置：

```json
{
  "mcpServers": {
    "clusterpilot": {
      "url": "http://127.0.0.1:2173/clusterpliot/mcp",
      "headers": {
        "Authorization": "Bearer cp_mcp_your_personal_key"
      }
    }
  }
}
```

### 2. 本地 Stdio 模式

```json
{
  "mcpServers": {
    "clusterpilot": {
      "command": "/path/to/ClusterPilot/.venv/bin/python3",
      "args": ["-m", "app.mcp_stdio"],
      "cwd": "/path/to/ClusterPilot"
    }
  }
}
```

---

## 环境变量说明

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `CLUSTERPILOT_HOST` | `0.0.0.0` | 监听地址 |
| `CLUSTERPILOT_PORT` | `2173` | 监听端口 |
| `CLUSTERPILOT_BASE_PATH` | `/clusterpliot` | URL 路径前缀（设为空则挂载在根路径 `/`） |
| `CLUSTERPILOT_DATA_DIR` | `./data` | 数据、密钥与上传文件目录 |
| `CLUSTERPILOT_MONITOR_INTERVAL` | `5` | 客机状态轮询间隔（秒） |
| `CLUSTERPILOT_SCHEDULER_INTERVAL` | `5` | 任务调度轮询间隔（秒） |
| `CLUSTERPILOT_ADMIN_USER` | `admin` | 首次启动默认管理员用户名 |
| `CLUSTERPILOT_ADMIN_PASSWORD` | `admin123` | 首次启动默认管理员密码 |
| `CLUSTERPILOT_SECRET_KEY` | 自动生成 | 可选，Fernet 加密密钥 |
| `CLUSTERPILOT_MCP_API_KEY` | 空 | 可选，全局兜底 MCP Bearer Token |
