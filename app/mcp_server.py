from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError

from app import __version__
MCP_TOOLS_VERSION = "2.10.0"
_NOTIFIED_MCP_ACTORS: set = set()
from app import database as db
from app.auth import audit_actor, get_client_ip, resolve_mcp_actor
from app.config import BASE_PATH
from app.llm_gateway import (
    get_or_sync_llm_models,
    list_llm_providers,
    normalize_base_url,
    resolve_provider_defaults,
    test_llm_connection,
)
from app.models import OccupancyConfig
from app.occupancy import apply_occupancy_config_smoothly, deploy_occupier, get_occupier_logs, start_occupier, stop_occupier
from app.scheduler import (
    cleanup_task_files,
    control_task as sched_control_task,
    diagnose_unschedulable_task,
    dispatch_queued_tasks,
    get_task_logs as sched_get_task_logs,
    normalize_task_resources_from_command,
    poll_server,
)
from app.ssh_manager import ssh_manager

MCP_PROTOCOL_VERSION = "2025-03-26"

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "name": "get_cluster_summary",
        "description": "获取集群总览：在线/离线客机数、总 GPU 与空闲 GPU 数、运行/排队/暂停任务数以及空闲占用程序运行状态。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_servers",
        "description": "列出所有受管的客机服务器及其最新系统状态（CPU、内存、磁盘、GPU 显存与利用率、到期释放剩余时间、空闲占用状态）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_server_status",
        "description": "查询指定服务器的详细系统状态与最近历史监控指标，可选触发实时 SSH 刷新。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "服务器 ID"},
                "refresh": {"type": "boolean", "description": "是否立即通过 SSH 刷新状态", "default": False},
            },
            "required": ["server_id"],
        },
    },
    {
        "name": "add_server",
        "description": "添加一台通过 SSH 密码或 SSH 私钥管理的客机服务器，可设置到期释放时间（release_at Unix 时间戳）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "服务器名称（唯一）"},
                "host": {"type": "string", "description": "IP 或主机名"},
                "port": {"type": "integer", "default": 22},
                "username": {"type": "string", "description": "SSH 用户名"},
                "auth_type": {"type": "string", "enum": ["password", "key"], "default": "password", "description": "认证方式：password(密码) 或 key(SSH 私钥)"},
                "password": {"type": "string", "description": "SSH 密码（auth_type=password 时必填）"},
                "ssh_private_key": {"type": "string", "description": "SSH 私钥 PEM/OpenSSH 内容（auth_type=key 时必填）"},
                "ssh_key_passphrase": {"type": "string", "description": "可选，SSH 私钥加密口令"},
                "work_dir": {"type": "string", "default": "~/clusterpilot_tasks"},
                "max_concurrent_tasks": {"type": "integer", "default": 2},
                "release_at": {"type": "number", "description": "可选，服务器到期释放时间戳 (Unix 秒)"},
                "release_in_minutes": {"type": "integer", "description": "可选，按剩余分钟数设置到期释放时间（例如 1440 表示 24 小时后到期，优先级低于 release_at）"},
                "release_buffer_minutes": {"type": "integer", "default": 10, "description": "到期前安全缓冲时间(分钟)"},
                "expiry_reminder_hours": {"type": "array", "items": {"type": "number"}, "description": "可选，到期前邮件倒计时提醒小时数列表，默认 [24]，支持多个如 [72, 24, 6]；传 [] 关闭提醒"},
                "proxy_id": {"type": "integer", "description": "可选，绑定网络代理 ID（可用 list_proxies 查询）"},
                "occupancy_enabled": {"type": "boolean", "default": True, "description": "是否启用空闲占用保活"},
                "notes": {"type": "string", "default": ""},
            },
            "required": ["name", "host", "username"],
        },
    },
    {
        "name": "update_server",
        "description": "修改受管客机配置，包括到期释放时间（release_at / release_in_minutes / clear_release_at）、SSH 密码或密钥、代理（proxy_id / clear_proxy）、标签与备注等；修改租期后会自动重新评估任务队列。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "目标客机 ID"},
                "name": {"type": "string"},
                "host": {"type": "string"},
                "port": {"type": "integer"},
                "username": {"type": "string"},
                "auth_type": {"type": "string", "enum": ["password", "key"]},
                "password": {"type": "string"},
                "ssh_private_key": {"type": "string"},
                "ssh_key_passphrase": {"type": "string"},
                "release_at": {"type": "number", "description": "新的到期释放时间戳 (Unix 秒)"},
                "release_in_minutes": {"type": "integer", "description": "按剩余分钟数设置新的到期释放时间"},
                "clear_release_at": {"type": "boolean", "default": False, "description": "设为 true 清除到期时间（改为无期限）"},
                "release_buffer_minutes": {"type": "integer"},
                "expiry_reminder_hours": {"type": "array", "items": {"type": "number"}, "description": "到期前邮件倒计时提醒小时数列表，如 [48, 24, 2]；传 [] 关闭提醒"},
                "proxy_id": {"type": "integer", "description": "绑定指定代理 ID"},
                "clear_proxy": {"type": "boolean", "default": False, "description": "设为 true 改为直连（取消代理）"},
                "work_dir": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["server_id"],
        },
    },
    {
        "name": "list_proxies",
        "description": "列出已配置的网络代理（HTTP / SOCKS5），供 add_server 或 update_server 绑定 proxy_id。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "remove_server",
        "description": "删除一台受管服务器（会断开其 SSH 连接）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "服务器 ID"},
            },
            "required": ["server_id"],
        },
    },
    {
        "name": "list_tasks",
        "description": "列出训练任务，可按状态或服务器 ID 过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "可选状态过滤: pending/queued/uploading/running/paused/completed/failed/stopped",
                },
                "server_id": {"type": "integer", "description": "可选服务器 ID 过滤"},
            },
        },
    },
    {
        "name": "get_task_detail",
        "description": "获取训练任务的完整配置、实时资源消耗（CPU%、内存 MB、GPU 显存 MB）和最近日志。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "任务 ID"},
                "include_logs": {"type": "boolean", "default": True},
                "log_lines": {"type": "integer", "default": 50},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "create_task",
        "description": "【核心算力执行入口】创建并追踪所有计算/训练/渲染/环境安装/数据处理任务。严禁用 run_remote_command 跑任何耗时任务或安装环境，一切计算负载必须通过本工具提交以便进入任务列表追踪进度与算力消耗。auto 模式优先调度自有客机，若所有客机不可用会自动降级调用 Colab；colab 模式默认按 AUTO (H100 -> A100 -> L4 -> G4 -> T4) 从最高性能显卡向下自动掉配，并在任务详情返回实际分配显卡。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "任务名称"},
                "command": {"type": "string", "description": "启动命令，例如 python3 train.py --epochs 10"},
                "assign_mode": {"type": "string", "enum": ["auto", "manual", "colab"], "default": "auto", "description": "分配模式：auto(智能调度，优先客机、全不可用时自动降级 Colab)、manual(手动指定客机)、colab(按需申请 Google Colab 算力)"},
                "server_id": {"type": "integer", "description": "manual 模式必填的目标服务器 ID"},
                "colab_account_id": {"type": "integer", "description": "colab 模式可选，指定 Google 账号 ID（留空自动选择余额最高的账号）"},
                "colab_accelerator": {"type": "string", "default": "AUTO", "description": "colab 模式 GPU/TPU 规格（支持动态发现的新卡型，可用 list_colab_accounts 查看当前账号同步到的可用显卡/TPU 列表），默认 AUTO 自动从最高性能显卡向下掉配"},
                "colab_high_mem": {"type": "boolean", "default": False, "description": "colab 模式是否启用高内存机型 (--high-mem)"},
                "colab_auto_stop_minutes": {"type": "integer", "default": 2, "description": "colab 模式任务完成后空闲自动停机释放的分钟数（默认 2 分钟，0=不自动停机）"},
                "gpu_count": {"type": "integer", "default": 1},
                "min_gpu_mem_mb": {"type": "integer", "default": 0},
                "gpu_indices": {"type": "string", "default": "", "description": "可选指定 GPU 编号，如 0,1"},
                "cpu_cores": {"type": "integer", "default": 1},
                "estimated_duration_minutes": {"type": "integer", "default": 60, "description": "预计耗时(分钟)，调度器会确保在客机释放前跑完"},
                "priority": {"type": "integer", "default": 5},
                "env_vars": {"type": "object", "additionalProperties": {"type": "string"}},
                "notes": {"type": "string", "default": ""},
                "auto_start": {"type": "boolean", "default": True},
            },
            "required": ["name", "command"],
        },
    },
    {
        "name": "update_task",
        "description": "编辑训练任务参数（名称、命令、分配方式、资源需求、预计耗时、环境变量、优先级等）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "name": {"type": "string"},
                "command": {"type": "string"},
                "assign_mode": {"type": "string", "enum": ["auto", "manual"]},
                "server_id": {"type": "integer"},
                "gpu_count": {"type": "integer"},
                "min_gpu_mem_mb": {"type": "integer"},
                "gpu_indices": {"type": "string"},
                "cpu_cores": {"type": "integer"},
                "estimated_duration_minutes": {"type": "integer"},
                "priority": {"type": "integer"},
                "env_vars": {"type": "object", "additionalProperties": {"type": "string"}},
                "notes": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "control_task",
        "description": "控制训练任务生命周期：start（启动）、pause（暂停）、resume（恢复）、stop（停止）、restart（重启）或 delete（删除）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "action": {
                    "type": "string",
                    "enum": ["start", "pause", "resume", "stop", "restart", "delete"],
                },
            },
            "required": ["task_id", "action"],
        },
    },
    {
        "name": "delete_task",
        "description": "删除指定训练任务（若正在运行会先自动停止）。",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "integer"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "get_task_logs",
        "description": "读取训练任务在客机上的最新标准输出/错误日志。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer"},
                "lines": {"type": "integer", "default": 120},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "configure_occupancy",
        "description": "调整指定客机（仅创建人或管理员可改）或当前用户个人默认的空闲保活占用参数（不传 server_id 即修改个人默认占用参数）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "可选，目标客机 ID；省略则修改当前用户新建客机的个人默认占用参数"},
                "enabled": {"type": "boolean"},
                "idle_threshold_seconds": {"type": "integer"},
                "gpu_enabled": {"type": "boolean"},
                "gpu_memory_ratio": {"type": "number", "description": "0.05 ~ 0.95"},
                "gpu_util_target": {"type": "integer", "description": "5 ~ 95 (%)"},
                "gpu_indices": {"type": "string", "description": "auto 或 0,1"},
                "cpu_enabled": {"type": "boolean"},
                "cpu_cores": {"type": "integer"},
                "cpu_util_target": {"type": "integer", "description": "5 ~ 95 (%)"},
                "memory_mb": {"type": "integer"},
                "python_path": {"type": "string"},
                "apply_now": {"type": "boolean", "default": False, "description": "如果占用程序正在运行，是否立即平滑热更新应用新参数"},
            },
        },
    },
    {
        "name": "control_occupancy",
        "description": "手动控制服务器上的空闲资源占用程序：deploy（部署）、start（启动）、stop（停止）、restart（重启）或 logs（查看日志）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer"},
                "action": {"type": "string", "enum": ["deploy", "start", "stop", "restart", "logs"]},
            },
            "required": ["server_id", "action"],
        },
    },
    {
        "name": "list_task_files",
        "description": "列出指定训练任务输出目录（或客机指定目录）中的文件列表与大小，用于查看训练产出文件（无需再创建读取任务）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "任务 ID（自动定位该任务的客机与输出目录）"},
                "server_id": {"type": "integer", "description": "可选，直接指定客机 ID（未传 task_id 时必填）"},
                "path": {"type": "string", "description": "可选，相对任务目录或绝对路径，默认列出任务输出目录"},
            },
        },
    },
    {
        "name": "read_remote_file",
        "description": "直接读取客机或训练任务输出目录中的结果文件（如 jsonl / json / csv / log），支持 text / base64 / gzip_base64 压缩回传及 sha256 校验，无需创建新的 Collect/Read 任务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "integer", "description": "任务 ID（自动定位该任务的客机与输出目录）"},
                "server_id": {"type": "integer", "description": "可选，直接指定客机 ID（未传 task_id 时必填）"},
                "path": {"type": "string", "description": "文件路径（相对于任务输出目录，或绝对路径）"},
                "offset_lines": {"type": "integer", "default": 1, "description": "起始行号（1-based，仅 text 模式）"},
                "max_lines": {"type": "integer", "default": 200, "description": "最多读取行数（最大 2000，仅 text 模式）"},
                "encoding": {"type": "string", "enum": ["text", "base64", "gzip_base64"], "default": "text", "description": "读取格式：text(按行)、base64(原始字节≤512KB)、gzip_base64(gzip压缩后base64，适合大 json/jsonl 文件≤4MB)"},
                "include_sha256": {"type": "boolean", "default": True, "description": "是否同时返回原文件 sha256 与字节大小"},
            },
            "required": ["path"],
        },
    },
    {
        "name": "upload_remote_file",
        "description": "上传文本或 base64 编码的文件内容到指定客机的目标路径（自动创建父目录，最大 10MB）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "目标客机 ID"},
                "remote_path": {"type": "string", "description": "远程文件路径（支持绝对路径、~/ 路径或相对于客机 work_dir 的路径）"},
                "content": {"type": "string", "description": "文件内容（text 模式为 UTF-8 文本，base64 模式为 base64 字符串）"},
                "encoding": {"type": "string", "enum": ["text", "base64"], "default": "text", "description": "内容编码：text 或 base64"},
            },
            "required": ["server_id", "remote_path", "content"],
        },
    },
    {
        "name": "run_remote_command",
        "description": "【仅限只读诊断探查】在指定客机上执行瞬时只读状态检查命令（如 ls/cat/head/tail/nvidia-smi/df/ps/git status，上限 25 秒）。严禁用于执行训练、渲染、编译、环境安装（pip/apt/conda install）或后台任务（nohup/tmux/&），违者会被系统直接拒绝报错！任何计算、渲染、脚本执行或环境配置工作必须使用 create_task 提交。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "目标客机 ID"},
                "command": {"type": "string", "description": "只读诊断 Shell 命令（严禁用于训练、渲染、安装依赖或后台任务）"},
                "cwd": {"type": "string", "description": "可选工作目录"},
                "timeout": {"type": "integer", "default": 15, "description": "超时秒数（1~25，默认 15）"},
            },
            "required": ["server_id", "command"],
        },
    },
    {
        "name": "list_colab_accounts",
        "description": "列出已绑定的 Google Colab 账号池，返回各账号剩余算力单元 (Compute Units)、每小时消耗速率与活跃实例数。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "refresh_colab_accounts",
        "description": "实时刷新指定或全部 Google Colab 账号的 Compute Units 余额与消耗速率。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "account_id": {"type": "integer", "description": "可选，指定刷新的 Colab 账号 ID；留空刷新全部账号"},
            },
        },
    },
    {
        "name": "stop_colab_server",
        "description": "停机释放运行中的 Google Colab 算力实例并自动从实例列表清理（立即停止扣除 Compute Units，历史任务仍保留实例名称记录）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "Colab 算力实例 ID"},
            },
            "required": ["server_id"],
        },
    },
    {
        "name": "list_resource_groups",
        "description": "列出当前用户可见的资源组（管理员可查看全部资源组及其成员和分配的算力）。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_server_history",
        "description": "查询指定客机/算力节点上的历史任务记录（包含谁跑了什么任务、运行时长、状态与算力消耗）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "server_id": {"type": "integer", "description": "目标客机 ID"},
                "limit": {"type": "integer", "default": 50},
            },
            "required": ["server_id"],
        },
    },
    {
        "name": "reorder_task_queue",
        "description": "调整排队中任务的执行顺序（仅管理员或资源创建人可调用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_ids": {"type": "array", "items": {"type": "integer"}, "description": "按期望执行顺序排列的 queued 任务 ID 列表"},
            },
            "required": ["task_ids"],
        },
    },
    {
        "name": "list_audit_logs",
        "description": "查询系统操作审计日志，可按操作人用户名、来源（web/mcp）或动作过滤。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "username": {"type": "string"},
                "source": {"type": "string", "enum": ["web", "mcp", "system"]},
                "action": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    },
    {
        "name": "list_llm_providers",
        "description": "获取平台内置的常用大模型厂商预设列表（OpenAI、Anthropic、DeepSeek、Gemini、OpenRouter、阿里云百炼、智谱等）及默认接口地址与协议格式。",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_llm_keys",
        "description": "列出当前用户个人保存的大模型 API Key 配置、已缓存可用模型列表与平台转发令牌（严格按用户隔离，不可跨用户查看或分享）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "refresh_stale_models": {"type": "boolean", "default": False, "description": "是否自动刷新未同步或隔日过期的上游模型列表"},
            },
        },
    },
    {
        "name": "list_llm_models",
        "description": "获取指定大模型密钥的可用模型列表（默认 refresh=auto：若未同步或隔日过期则自动通过根地址+Key+代理向厂商拉取最新列表并缓存）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "integer", "description": "模型密钥 ID"},
                "refresh": {"type": "string", "enum": ["auto", "true", "false"], "default": "auto", "description": "刷新策略：auto(隔日自动拉新) / true(强制拉新) / false(仅读缓存)"},
            },
            "required": ["key_id"],
        },
    },
    {
        "name": "create_llm_key",
        "description": "为当前用户保存一个新的大模型 API Key 配置（同一厂商可保存多个 Key，支持自定义厂商链接与复用平台网络代理），返回平台转发令牌供客机任务调用。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string", "description": "厂商标识（如 openai / anthropic / deepseek / gemini / openrouter / custom 等，可用 list_llm_providers 查询）"},
                "name": {"type": "string", "description": "配置名称（当前用户内唯一，如 OpenAI-主力）"},
                "api_key": {"type": "string", "description": "上游大模型厂商的真实 API Key"},
                "base_url": {"type": "string", "description": "可选，上游接口地址 Base URL；预设厂商可留空自动填入，custom 厂商必填"},
                "api_format": {"type": "string", "enum": ["openai", "anthropic", "gemini", "custom"], "description": "可选，协议格式，预设厂商自动匹配"},
                "default_model": {"type": "string", "description": "可选，默认模型名称（如 gpt-4o-mini / deepseek-chat）"},
                "available_models": {"type": "array", "items": {"type": "string"}, "description": "可选，已拉取的可用模型 ID 列表"},
                "proxy_id": {"type": "integer", "description": "可选，绑定平台网络代理 ID（与客机复用同一套代理，可用 list_proxies 查询）"},
                "is_active": {"type": "boolean", "default": True, "description": "是否启用转发"},
                "notes": {"type": "string", "default": ""},
            },
            "required": ["provider", "name", "api_key"],
        },
    },
    {
        "name": "update_llm_key",
        "description": "修改当前用户的个人大模型 API Key 配置（支持更换上游 Key、修改代理、更新模型列表、启停或轮换平台转发令牌）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "integer", "description": "模型密钥 ID"},
                "name": {"type": "string"},
                "base_url": {"type": "string"},
                "api_format": {"type": "string", "enum": ["openai", "anthropic", "gemini", "custom"]},
                "api_key": {"type": "string", "description": "可选，新的上游 API Key"},
                "default_model": {"type": "string"},
                "available_models": {"type": "array", "items": {"type": "string"}, "description": "可选，更新缓存的可用模型 ID 列表"},
                "proxy_id": {"type": "integer", "description": "可选，绑定代理 ID"},
                "clear_proxy": {"type": "boolean", "default": False, "description": "设为 true 清除代理改为直连"},
                "is_active": {"type": "boolean"},
                "rotate_relay_token": {"type": "boolean", "default": False, "description": "设为 true 重新生成平台转发令牌"},
                "notes": {"type": "string"},
            },
            "required": ["key_id"],
        },
    },
    {
        "name": "delete_llm_key",
        "description": "删除当前用户的个人大模型 API Key 配置，对应平台转发令牌立即失效。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "integer", "description": "模型密钥 ID"},
            },
            "required": ["key_id"],
        },
    },
    {
        "name": "test_llm_key",
        "description": "测试当前用户指定大模型 API Key 的上游连通性（如绑定了代理则经由代理发起测试）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "integer", "description": "模型密钥 ID"},
            },
            "required": ["key_id"],
        },
    },
]

# MCP ToolAnnotations (2025-03-26 spec):
# Separates tools into Read-only / Edit (non-destructive) / Destructive categories
# so MCP clients can assign appropriate default permission levels.
_TOOL_ANNOTATIONS: Dict[str, Dict[str, Any]] = {
    # --- Read-only (只读查询类) ---
    "get_cluster_summary": {"title": "获取集群总览", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_servers": {"title": "列出算力节点", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "get_server_status": {"title": "查询节点状态", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_proxies": {"title": "列出网络代理", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_tasks": {"title": "列出训练任务", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "get_task_detail": {"title": "查看任务详情", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "get_task_logs": {"title": "读取任务日志", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_task_files": {"title": "列出任务产物文件", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "read_remote_file": {"title": "读取远程文件", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "run_remote_command": {"title": "只读诊断命令", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "list_colab_accounts": {"title": "列出 Colab 账号", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_resource_groups": {"title": "列出资源组", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "get_server_history": {"title": "查询节点历史记录", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_audit_logs": {"title": "查询审计日志", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_llm_providers": {"title": "列出大模型厂商预设", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_llm_keys": {"title": "列出个人大模型密钥", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "list_llm_models": {"title": "获取并同步可用模型列表", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "test_llm_key": {"title": "测试大模型连通性", "readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    # --- Edit / Non-destructive Write (编辑与调度类) ---
    "add_server": {"title": "添加算力节点", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    "update_server": {"title": "修改算力节点配置", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "create_task": {"title": "创建并提交任务", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": True},
    "update_task": {"title": "修改任务参数", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "configure_occupancy": {"title": "配置空闲占用参数", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "control_occupancy": {"title": "控制空闲占用程序", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "refresh_colab_accounts": {"title": "刷新 Colab 余额", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    "reorder_task_queue": {"title": "调整任务队列顺序", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "upload_remote_file": {"title": "上传文件到客机", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    "create_llm_key": {"title": "保存个人大模型密钥", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    "update_llm_key": {"title": "修改个人大模型密钥", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    # --- Destructive (高风险/删除与停机类) ---
    "remove_server": {"title": "删除算力节点", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "control_task": {"title": "控制任务生命周期", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
    "delete_task": {"title": "删除训练任务", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
    "stop_colab_server": {"title": "停机释放 Colab 实例", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": True},
    "delete_llm_key": {"title": "删除个人大模型密钥", "readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
}

for _tool in TOOLS_SPEC:
    _ann = _TOOL_ANNOTATIONS.get(_tool["name"])
    if _ann:
        _tool["annotations"] = dict(_ann)


def _format_validation_error(exc: ValidationError) -> str:
    parts: List[str] = []
    for err in exc.errors():
        loc = ".".join(str(x) for x in (err.get("loc") or ()))
        msg = str(err.get("msg") or "参数不合法")
        parts.append(f"{loc}: {msg}" if loc else msg)
    return "参数校验失败: " + "; ".join(parts) if parts else "参数校验失败"


def _cluster_summary_data() -> Dict[str, Any]:
    servers = db.list_servers()
    tasks = db.list_tasks()
    online = [s for s in servers if s["status"] == "online"]
    expired = [s for s in servers if s.get("is_expired")]
    expiring_soon = [s for s in servers if s.get("is_expiring_soon")]
    total_gpus = sum(len((s.get("last_metrics") or {}).get("gpus") or []) for s in online)
    allocated_gpus = sum(len(db.get_allocated_gpus_on_server(int(s["id"]))) for s in online)
    occ_running = sum(1 for s in servers if s.get("occupancy_status") == "running")

    status_counts: Dict[str, int] = {}
    for t in tasks:
        st = t["status"]
        status_counts[st] = status_counts.get(st, 0) + 1

    disk_warning_servers = [
        {"id": s["id"], "name": s["name"], "disk_percent": float((s.get("last_metrics") or {}).get("disk_percent", 0))}
        for s in online
        if float((s.get("last_metrics") or {}).get("disk_percent", 0)) >= 90.0
    ]

    colab_accounts = db.list_colab_accounts()
    colab_total_cu = round(sum(float(a.get("current_balance") or 0.0) for a in colab_accounts), 2)
    colab_total_rate = round(sum(float(a.get("consumption_rate_hourly") or 0.0) for a in colab_accounts), 2)
    colab_active_insts = sum(int(a.get("assignments_count") or 0) for a in colab_accounts)

    return {
        "servers_total": len(servers),
        "servers_online": len(online),
        "servers_offline": len(servers) - len(online),
        "servers_expired": len(expired),
        "servers_expiring_soon": len(expiring_soon),
        "colab_accounts_total": len(colab_accounts),
        "colab_total_balance_cu": colab_total_cu,
        "colab_total_rate_hourly": colab_total_rate,
        "colab_active_assignments": colab_active_insts,
        "gpus_total": total_gpus,
        "gpus_allocated": allocated_gpus,
        "gpus_free": max(0, total_gpus - allocated_gpus),
        "occupancy_running_servers": occ_running,
        "tasks_total": len(tasks),
        "tasks_by_status": status_counts,
        "disk_warning_servers": disk_warning_servers,
    }


def _check_prohibited_remote_command(cmd: str) -> Optional[str]:
    """Reject compute workloads, package installs, and background jobs in run_remote_command so agents use create_task."""
    import re
    low = cmd.lower()
    patterns = [
        (r"\b(nohup|tmux|screen|disown|setsid)\b", "后台驻留命令 (nohup/tmux/screen)"),
        (r"(^|[^&])&\s*($|[;#])", "后台运行符 (&)"),
        (r"\b(torchrun|deepspeed|accelerate\s+launch|srun|mpirun)\b", "分布式训练启动器"),
        (r"\b(blender)\b.*(-b|--background|-P|--python)", "Blender 渲染/建模任务"),
        (r"\b(pip|pip3|uv\s+pip|conda|mamba)\s+install\b", "Python 依赖包安装"),
        (r"\b(apt|apt-get|yum|dnf)\s+(install|upgrade)\b", "系统软件包安装"),
        (r"\b(cmake\s+--build|make\s+-j|cargo\s+build|nvcc)\b", "编译构建任务"),
        (r"\bpython3?\b.*\b(train|finetune|eval|infer|render|benchmark)[A-Za-z0-9_.-]*\.py\b", "Python 训练/推理/渲染脚本"),
    ]
    for pat, reason in patterns:
        if re.search(pat, low):
            return (
                f"禁止通过 run_remote_command 执行【{reason}】（会导致平台无法在任务列表中追踪进度、日志与算力消耗）。"
                "请立即改用 create_task 提交该任务，随后用 get_task_detail / get_task_logs 查看执行状态与输出！"
            )
    return None


def _execute_tool(name: str, args: Dict[str, Any], actor: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    act = actor or {"user_id": None, "username": "mcp", "source": "mcp", "mcp_key_name": ""}
    act_uid = int(act["user_id"]) if act.get("user_id") else None
    act_user = db.get_user(act_uid) if act_uid else None
    is_admin = bool(not act_user or act_user.get("role") == "admin")

    if name == "get_cluster_summary":
        if is_admin:
            return _cluster_summary_data()
        from app.ws_manager import build_live_snapshot, filter_snapshot_for_user
        return filter_snapshot_for_user(build_live_snapshot(), act_user)["summary"]

    if name == "list_servers":
        srvs = db.list_servers()
        if not is_admin and act_user:
            vis = db.get_visible_server_ids_for_user(act_user)
            if vis is not None:
                srvs = [s for s in srvs if int(s["id"]) in vis]
        return {"servers": srvs}

    if name == "get_server_status":
        sid = int(args["server_id"])
        server = db.get_server(sid, include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {sid} 不存在"}
        if args.get("refresh"):
            poll_server(server)
        fresh = db.get_server(sid)
        return {
            "server": fresh,
            "history": db.get_metric_history(sid, limit=30),
        }

    if name == "add_server":
        import time as _time
        payload = dict(args)
        if payload.get("proxy_id") is not None:
            pid = int(payload["proxy_id"])
            if not db.get_proxy(pid):
                return {"ok": False, "error": f"指定的代理 ID {pid} 不存在"}
            payload["proxy_id"] = pid
        if not payload.get("release_at") and payload.get("release_in_minutes"):
            payload["release_at"] = _time.time() + max(0, int(payload["release_in_minutes"])) * 60
        if "occupancy_enabled" in payload:
            base_occ = db.get_default_occupancy_config(user_id=act_uid)
            base_occ["enabled"] = bool(payload["occupancy_enabled"])
            payload["occupancy_config"] = base_occ
        if act_user:
            payload["owner_user_id"] = int(act_user["id"])
            payload["owner_username"] = act_user["username"]
        created = db.create_server(payload)
        audit_actor(
            act,
            "server.create",
            target_type="server",
            target_id=created["id"],
            target_name=created["name"],
            detail=f"host={created['host']}:{created['port']}",
        )
        return {"ok": True, "server": created}

    if name == "update_server":
        import time as _time
        sid = int(args["server_id"])
        existing = db.get_server(sid)
        if not existing:
            return {"ok": False, "error": f"服务器 {sid} 不存在"}
        if act_user and not db.can_manage_server(act_user, existing):
            return {"ok": False, "error": "仅管理员或该算力创建人可修改此节点"}
        updates = {k: v for k, v in args.items() if k != "server_id" and v is not None}
        if not updates.get("clear_proxy") and updates.get("proxy_id") is not None:
            pid = int(updates["proxy_id"])
            if not db.get_proxy(pid):
                return {"ok": False, "error": f"指定的代理 ID {pid} 不存在"}
            updates["proxy_id"] = pid
        if not updates.get("release_at") and updates.get("release_in_minutes") is not None:
            mins = int(updates.pop("release_in_minutes"))
            if mins > 0:
                updates["release_at"] = _time.time() + mins * 60
            else:
                updates["clear_release_at"] = True
        updated = db.update_server(sid, updates)
        if any(k in updates for k in ("host", "port", "username", "auth_type", "password", "ssh_private_key", "ssh_key_passphrase", "proxy_id", "clear_proxy")):
            ssh_manager.close_server(sid)
        if any(k in updates for k in ("release_at", "clear_release_at", "release_buffer_minutes")):
            dispatch_queued_tasks()
        audit_actor(
            act,
            "server.update",
            target_type="server",
            target_id=sid,
            target_name=(updated or existing)["name"],
            detail=",".join(sorted(updates.keys())),
        )
        return {"ok": True, "server": updated}

    if name == "list_proxies":
        return {"proxies": db.list_proxies()}

    if name == "remove_server":
        sid = int(args["server_id"])
        existing = db.get_server(sid)
        if not existing:
            return {"ok": False, "server_id": sid, "error": f"服务器 {sid} 不存在"}
        if act_user and not db.can_manage_server(act_user, existing):
            return {"ok": False, "server_id": sid, "error": "仅管理员或该算力创建人可删除此节点"}
        ssh_manager.close_server(sid)
        deleted = db.delete_server(sid)
        if deleted:
            audit_actor(
                act,
                "server.delete",
                target_type="server",
                target_id=sid,
                target_name=existing["name"] if existing else str(sid),
            )
        return {"ok": deleted, "server_id": sid}

    if name == "list_tasks":
        tasks = db.list_tasks(
            status=args.get("status"),
            server_id=args.get("server_id"),
        )
        if not is_admin and act_uid:
            tasks = [t for t in tasks if int(t.get("created_by_user_id") or 0) == act_uid]
        return {"tasks": tasks}

    if name == "get_task_detail":
        tid = int(args["task_id"])
        task = db.get_task(tid)
        if not task:
            return {"ok": False, "error": f"任务 {tid} 不存在"}
        asid = task.get("assigned_server_id") or task.get("server_id")
        if asid:
            srv = db.get_server(int(asid))
            if srv:
                task["assigned_server_name"] = srv.get("name", "")
                gpus = (srv.get("last_metrics") or {}).get("gpus") or []
                if gpus:
                    task["hardware_gpus"] = [g.get("name") for g in gpus if g.get("name")]
                if srv.get("provider") == "colab" and srv.get("colab_accelerator"):
                    task["actual_colab_accelerator"] = srv["colab_accelerator"]
        result: Dict[str, Any] = {"task": task}
        if args.get("include_logs", True):
            _, logs = sched_get_task_logs(tid, lines=int(args.get("log_lines", 50)))
            result["logs"] = logs
        return result

    if name == "create_task":
        payload = dict(args)
        assign_mode = str(payload.get("assign_mode") or "auto")
        raw_sid = payload.get("server_id")
        if assign_mode == "manual":
            if raw_sid is None or str(raw_sid).strip() == "":
                return {"ok": False, "error": "manual 模式必须指定目标 server_id"}
        if raw_sid is not None and str(raw_sid).strip() != "":
            try:
                sid_int = int(raw_sid)
            except (TypeError, ValueError):
                return {"ok": False, "error": f"无效的 server_id: {raw_sid}"}
            if not db.get_server(sid_int):
                return {"ok": False, "error": f"指定的服务器 ID {sid_int} 不存在"}
            payload["server_id"] = sid_int

        warnings = normalize_task_resources_from_command(
            payload,
            explicit_gpu_count=("gpu_count" in args),
        )
        payload["created_by_user_id"] = act.get("user_id")
        payload["created_by_username"] = act.get("username", "")
        task = db.create_task(payload)
        queue_reason = ""
        if task["status"] == "queued":
            dispatch_queued_tasks()
            task = db.get_task(int(task["id"])) or task
            if task["status"] == "queued":
                diag = diagnose_unschedulable_task(task)
                if diag:
                    queue_reason = diag
                    task = db.update_task(int(task["id"]), {"error_message": diag}) or task
                    warnings.append(diag)
        audit_actor(
            act,
            "task.create",
            target_type="task",
            target_id=task["id"],
            target_name=task["name"],
            detail=f"mode={task['assign_mode']} gpu={task['gpu_count']} est={task['estimated_duration_minutes']}m",
        )
        res: Dict[str, Any] = {"ok": True, "task": task}
        if queue_reason:
            res["queue_reason"] = queue_reason
        if warnings:
            res["warnings"] = warnings
        return res

    if name == "update_task":
        tid = int(args["task_id"])
        if not db.get_task(tid):
            return {"ok": False, "error": f"任务 {tid} 不存在"}
        updates = {k: v for k, v in args.items() if k != "task_id"}
        if "server_id" in updates and updates["server_id"] is not None:
            raw_sid = updates["server_id"]
            if str(raw_sid).strip() == "":
                updates["server_id"] = None
            else:
                try:
                    sid_int = int(raw_sid)
                except (TypeError, ValueError):
                    return {"ok": False, "error": f"无效的 server_id: {raw_sid}"}
                if not db.get_server(sid_int):
                    return {"ok": False, "error": f"指定的服务器 ID {sid_int} 不存在"}
                if not is_admin and act_user:
                    vis = db.get_visible_server_ids_for_user(act_user)
                    if vis is not None and sid_int not in vis:
                        return {"ok": False, "error": f"无权访问服务器 ID {sid_int}"}
                updates["server_id"] = sid_int
        updated = db.update_task(tid, updates)
        if not updated:
            return {"ok": False, "error": f"任务 {tid} 不存在"}
        if updated.get("status") == "queued":
            dispatch_queued_tasks()
            updated = db.get_task(tid) or updated
        audit_actor(
            act,
            "task.update",
            target_type="task",
            target_id=tid,
            target_name=updated["name"],
            detail=f"fields={','.join(updates.keys())}",
        )
        return {"ok": True, "task": updated}

    if name == "delete_task":
        tid = int(args["task_id"])
        task = db.get_task(tid)
        if not task:
            return {"ok": False, "error": f"任务 {tid} 不存在"}
        if task["status"] in ("running", "paused"):
            sched_control_task(tid, "stop")
        cleanup_task_files(task, clean_remote=True)
        db.delete_task(tid)
        audit_actor(act, "task.delete", target_type="task", target_id=tid, target_name=task["name"])
        return {"ok": True, "message": f"任务 {tid} 已删除"}

    if name == "control_task":
        tid = int(args["task_id"])
        action = str(args["action"])
        task = db.get_task(tid)
        if not task:
            return {"ok": False, "error": f"任务 {tid} 不存在"}
        if action == "delete":
            if task["status"] in ("running", "paused"):
                sched_control_task(tid, "stop")
            cleanup_task_files(task, clean_remote=True)
            db.delete_task(tid)
            audit_actor(act, "task.delete", target_type="task", target_id=tid, target_name=task["name"])
            return {"ok": True, "message": f"任务 {tid} 已删除"}
        ok, msg = sched_control_task(tid, action)
        audit_actor(
            act,
            f"task.{action}",
            target_type="task",
            target_id=tid,
            target_name=task["name"],
            detail=msg,
        )
        return {"ok": ok, "message": msg, "task": db.get_task(tid)}

    if name == "get_task_logs":
        tid = int(args["task_id"])
        ok, logs = sched_get_task_logs(tid, lines=int(args.get("lines", 120)))
        return {"ok": ok, "logs": logs}

    if name == "configure_occupancy":
        raw_sid = args.get("server_id")
        if raw_sid is None or str(raw_sid).strip() == "":
            merged = dict(db.get_default_occupancy_config(user_id=act_uid) or {})
            for k in OccupancyConfig.model_fields:
                if k in args and args[k] is not None:
                    merged[k] = args[k]
            validated = db.set_default_occupancy_config(merged, user_id=act_uid)
            audit_actor(act, "occupancy.update_defaults", target_type="settings", target_name="user_default_occupancy", detail=f"enabled={validated['enabled']}")
            return {"ok": True, "message": "个人默认占用参数已更新", "occupancy_config": validated}
        sid = int(raw_sid)
        server = db.get_server(sid, include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {sid} 不存在"}
        if act_user and not db.can_manage_server(act_user, server):
            return {"ok": False, "error": "仅管理员或该算力创建人可配置空闲保活占用"}
        merged = dict(server.get("occupancy_config") or {})
        for k in OccupancyConfig.model_fields:
            if k in args and args[k] is not None:
                merged[k] = args[k]
        validated = OccupancyConfig(**merged).model_dump()
        db.update_server(sid, {"occupancy_config": validated})
        msg = "空闲占用参数已更新"
        fresh_with_pw = db.get_server(sid, include_password=True)
        if fresh_with_pw and (args.get("apply_now", True)):
            _, msg = apply_occupancy_config_smoothly(fresh_with_pw)
        audit_actor(
            act,
            "occupancy.configure",
            target_type="server",
            target_id=sid,
            target_name=server["name"],
            detail=f"enabled={validated['enabled']} gpu_mem={validated['gpu_memory_ratio']} gpu_util={validated['gpu_util_target']}%",
        )
        return {"ok": True, "message": msg, "occupancy_config": validated}

    if name == "control_occupancy":
        sid = int(args["server_id"])
        action = str(args["action"])
        server = db.get_server(sid, include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {sid} 不存在"}
        if act_user and not db.can_manage_server(act_user, server):
            return {"ok": False, "error": "仅管理员或该算力创建人可控制空闲保活占用"}
        if action == "logs":
            return {"ok": True, "logs": get_occupier_logs(server)}
        if action == "deploy":
            ok, msg = deploy_occupier(server, force=True)
        elif action == "start":
            ok, msg = start_occupier(server)
        elif action == "stop":
            ok, msg = stop_occupier(server)
        elif action == "restart":
            stop_occupier(server)
            ok, msg = start_occupier(server)
        else:
            return {"ok": False, "error": f"不支持的占用程序操作: {action}"}
        audit_actor(
            act,
            f"occupancy.{action}",
            target_type="server",
            target_id=sid,
            target_name=server["name"],
            detail=msg,
        )
        return {"ok": ok, "message": msg}

    if name == "list_task_files":
        import posixpath
        import shlex
        task_id = args.get("task_id")
        server_id = args.get("server_id")
        base_dir = ""
        if task_id is not None:
            task = db.get_task(int(task_id))
            if not task:
                return {"ok": False, "error": f"任务 {task_id} 不存在"}
            server_id = task.get("assigned_server_id") or task.get("server_id")
            base_dir = task.get("remote_dir") or ""
        if not server_id:
            return {"ok": False, "error": "请提供有效的 task_id 或 server_id"}
        server = db.get_server(int(server_id), include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {server_id} 不存在"}
        req_path = str(args.get("path") or "").strip()
        if req_path:
            target_dir = req_path if req_path.startswith("/") or req_path.startswith("~") else (posixpath.join(base_dir, req_path) if base_dir else req_path)
        else:
            target_dir = base_dir or server.get("work_dir", "~/clusterpilot_tasks")
        resolved = ssh_manager.resolve_remote_path(server, target_dir)
        code, out, err = ssh_manager.exec_command(server, f"ls -la --color=never {shlex.quote(resolved)} | head -n 200", timeout=15)
        if code != 0:
            return {"ok": False, "error": err.strip() or f"无法列出目录 {resolved}"}
        return {"ok": True, "server_id": int(server_id), "path": resolved, "listing": out}

    if name == "read_remote_file":
        import posixpath
        import shlex
        task_id = args.get("task_id")
        server_id = args.get("server_id")
        base_dir = ""
        if task_id is not None:
            task = db.get_task(int(task_id))
            if not task:
                return {"ok": False, "error": f"任务 {task_id} 不存在"}
            server_id = task.get("assigned_server_id") or task.get("server_id")
            base_dir = task.get("remote_dir") or ""
        if not server_id:
            return {"ok": False, "error": "请提供有效的 task_id 或 server_id"}
        server = db.get_server(int(server_id), include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {server_id} 不存在"}
        req_path = str(args.get("path") or "").strip()
        if not req_path:
            return {"ok": False, "error": "path 不能为空"}
        target_file = req_path if req_path.startswith("/") or req_path.startswith("~") else (posixpath.join(base_dir, req_path) if base_dir else req_path)
        resolved = ssh_manager.resolve_remote_path(server, target_file)
        enc = str(args.get("encoding") or "text").lower()
        include_sha = bool(args.get("include_sha256", True))
        qres = shlex.quote(resolved)
        meta_cmd = (
            f"if [ -f {qres} ]; then "
            f"SZ=$(wc -c < {qres} 2>/dev/null | tr -d ' '); "
            f"SHA=$( (sha256sum {qres} 2>/dev/null || shasum -a 256 {qres} 2>/dev/null) | awk '{{print $1}}'); "
            f"echo \"__META__ ${{SZ:-0}} ${{SHA:-}}\"; "
            f"else echo '__NOT_FOUND__'; exit 1; fi"
        )
        if enc == "gzip_base64":
            body_cmd = f"head -c 4194304 {qres} | gzip -c | base64 | tr -d '\\n'"
        elif enc == "base64":
            body_cmd = f"head -c 524288 {qres} | base64 | tr -d '\\n'"
        else:
            start_ln = max(1, int(args.get("offset_lines") or 1))
            max_ln = max(1, min(2000, int(args.get("max_lines") or 200)))
            end_ln = start_ln + max_ln - 1
            body_cmd = f"sed -n '{start_ln},{end_ln}p' {qres}"

        if include_sha:
            cmd = f"{meta_cmd} && {body_cmd}"
        else:
            cmd = f"if [ -f {qres} ]; then {body_cmd}; else echo '__NOT_FOUND__'; exit 1; fi"

        code, out, err = ssh_manager.exec_command(server, cmd, timeout=30)
        if code != 0 or out.strip() == "__NOT_FOUND__":
            return {"ok": False, "error": err.strip() or f"文件不存在或无法读取: {resolved}"}

        size_bytes = None
        sha256_val = None
        content = out
        if include_sha and out.startswith("__META__ "):
            first_nl = out.find("\n")
            meta_line = out if first_nl == -1 else out[:first_nl]
            content = "" if first_nl == -1 else out[first_nl + 1:]
            parts = meta_line.split()
            if len(parts) >= 2 and parts[1].isdigit():
                size_bytes = int(parts[1])
            if len(parts) >= 3:
                sha256_val = parts[2]

        audit_actor(
            act,
            "file.read",
            target_type="server",
            target_id=int(server_id),
            target_name=server["name"],
            detail=f"path={resolved} encoding={enc}",
        )
        res_obj: Dict[str, Any] = {
            "ok": True,
            "server_id": int(server_id),
            "path": resolved,
            "encoding": enc,
            "content": content,
        }
        if size_bytes is not None:
            res_obj["size_bytes"] = size_bytes
        if sha256_val:
            res_obj["sha256"] = sha256_val
        return res_obj

    if name == "upload_remote_file":
        import base64
        import os as _os
        import posixpath
        import tempfile

        server_id = int(args["server_id"])
        req_path = str(args.get("remote_path") or "").strip()
        if not req_path:
            return {"ok": False, "error": "remote_path 不能为空"}
        server = db.get_server(server_id, include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {server_id} 不存在"}
        if not is_admin and act_user:
            vis = db.get_visible_server_ids_for_user(act_user)
            if vis is not None and server_id not in vis:
                return {"ok": False, "error": "无权访问该算力节点"}
        enc = str(args.get("encoding") or "text").lower()
        raw_content = args.get("content")
        if raw_content is None:
            return {"ok": False, "error": "content 不能为空"}
        try:
            if enc == "base64":
                data_bytes = base64.b64decode(str(raw_content))
            else:
                data_bytes = str(raw_content).encode("utf-8")
        except Exception as exc:
            return {"ok": False, "error": f"文件内容解码失败: {exc}"}
        if len(data_bytes) > 10 * 1024 * 1024:
            return {"ok": False, "error": "单次 MCP 上传文件不能超过 10MB"}

        base_dir = server.get("work_dir") or "~/clusterpilot_tasks"
        target_file = req_path if req_path.startswith("/") or req_path.startswith("~") else posixpath.join(base_dir, req_path)
        resolved = ssh_manager.resolve_remote_path(server, target_file)
        parent_dir = posixpath.dirname(resolved)
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(data_bytes)
                tmp_path = tf.name
            if parent_dir:
                ssh_manager.ensure_remote_dir(server, parent_dir)
            ssh_manager.upload_file(server, tmp_path, resolved)
        finally:
            if tmp_path and _os.path.exists(tmp_path):
                try:
                    _os.remove(tmp_path)
                except Exception:
                    pass
        audit_actor(
            act,
            "server.upload",
            target_type="server",
            target_id=server_id,
            target_name=server["name"],
            detail=f"path={resolved} bytes={len(data_bytes)}",
        )
        return {
            "ok": True,
            "server_id": server_id,
            "remote_path": resolved,
            "size_bytes": len(data_bytes),
        }

    if name == "run_remote_command":
        import shlex
        server_id = int(args["server_id"])
        command = str(args.get("command") or "").strip()
        if not command:
            return {"ok": False, "error": "command 不能为空"}
        violation = _check_prohibited_remote_command(command)
        if violation:
            return {"ok": False, "error": violation, "required_tool": "create_task"}
        server = db.get_server(server_id, include_password=True)
        if not server:
            return {"ok": False, "error": f"服务器 {server_id} 不存在"}
        if not is_admin and act_user:
            vis = db.get_visible_server_ids_for_user(act_user)
            if vis is not None and server_id not in vis:
                return {"ok": False, "error": "无权访问该算力节点"}
        timeout = max(1, min(25, int(args.get("timeout") or 15)))
        cwd = str(args.get("cwd") or "").strip()
        exec_cmd = f"cd {shlex.quote(cwd)} && {command}" if cwd else command
        code, out, err = ssh_manager.exec_command(server, exec_cmd, timeout=timeout)
        max_bytes = 131072
        truncated = len(out) > max_bytes or len(err) > max_bytes
        audit_actor(
            act,
            "server.exec",
            target_type="server",
            target_id=server_id,
            target_name=server["name"],
            detail=command[:180],
        )
        return {
            "ok": code == 0,
            "server_id": server_id,
            "exit_code": code,
            "stdout": out[:max_bytes],
            "stderr": err[:max_bytes],
            "truncated": truncated,
        }

    if name == "list_colab_accounts":
        from app.colab_manager import DEFAULT_GPU_TIERS, DEFAULT_TPU_TIERS, sort_gpu_tiers
        accounts = db.list_colab_accounts()
        if not is_admin and act_user:
            vis = db.get_visible_colab_account_ids_for_user(act_user)
            if vis is not None:
                accounts = [a for a in accounts if int(a["id"]) in vis]
        merged_gpus: List[str] = []
        merged_tpus: List[str] = []
        for a in accounts:
            merged_gpus.extend(a.get("eligible_gpus") or [])
            for t in (a.get("eligible_tpus") or []):
                if t not in merged_tpus:
                    merged_tpus.append(t)
        avail_gpus = sort_gpu_tiers(merged_gpus) if merged_gpus else list(DEFAULT_GPU_TIERS)
        avail_tpus = sorted(merged_tpus, reverse=True) if merged_tpus else list(DEFAULT_TPU_TIERS)
        return {
            "accounts": accounts,
            "total_balance_cu": round(sum(float(a.get("current_balance") or 0.0) for a in accounts), 2),
            "available_gpus": avail_gpus,
            "available_tpus": avail_tpus,
            "available_accelerators": avail_gpus + avail_tpus + ["NONE"],
        }

    if name == "refresh_colab_accounts":
        import time as _time
        from app.colab_manager import fetch_account_ccu

        def _persist_cb(aid: int, tok: str, exp: float):
            db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})

        req_id = args.get("account_id")
        targets = [db.get_colab_account(int(req_id), include_secrets=True)] if req_id is not None else db.list_colab_accounts(include_secrets=True)
        targets = [t for t in targets if t]
        if req_id is not None and not targets:
            return {"ok": False, "error": f"Colab 账号 {req_id} 不存在"}
        results = []
        for acc in targets:
            try:
                ccu = fetch_account_ccu(acc, persist_cb=_persist_cb)
                updated = db.update_colab_account(int(acc["id"]), {
                    **ccu,
                    "last_synced_at": _time.time(),
                    "last_error": "",
                })
                results.append(updated or acc)
            except Exception as exc:
                db.update_colab_account(int(acc["id"]), {"last_error": str(exc)})
                results.append({"id": acc["id"], "email": acc["email"], "error": str(exc)})
        return {"ok": True, "accounts": results}

    if name == "stop_colab_server":
        from app.colab_manager import fetch_account_ccu, unassign_colab_runtime
        import time as _time

        sid = int(args["server_id"])
        srv = db.get_server(sid, include_password=True)
        if not srv or srv.get("provider") != "colab":
            return {"ok": False, "error": f"服务器 {sid} 不存在或不是 Colab 实例"}
        if act_user and not db.can_manage_server(act_user, srv):
            return {"ok": False, "error": "仅管理员或该实例创建人可释放此 Colab 实例"}
        ep = (srv.get("colab_endpoint") or "").strip()
        acc = db.get_colab_account(int(srv["colab_account_id"]), include_secrets=True) if srv.get("colab_account_id") else None
        if ep and acc:
            def _persist_cb(aid: int, tok: str, exp: float):
                db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})
            try:
                unassign_colab_runtime(acc, ep, persist_cb=_persist_cb)
                ccu = fetch_account_ccu(acc, persist_cb=_persist_cb)
                db.update_colab_account(int(acc["id"]), {**ccu, "last_synced_at": _time.time(), "last_error": ""})
            except Exception:
                pass
        ssh_manager.close_server(sid)
        db.delete_server(sid)
        audit_actor(act, "colab.stop", target_type="server", target_id=sid, target_name=srv["name"])
        return {"ok": True, "message": f"已停机释放并清理 Colab 实例 {srv['name']}"}

    if name == "list_resource_groups":
        groups = db.list_resource_groups()
        u = db.get_user(int(act["user_id"])) if act.get("user_id") else None
        if u and u.get("role") != "admin":
            uid = int(u["id"])
            groups = [g for g in groups if uid in (g.get("member_ids") or [])]
        return {"groups": groups}

    if name == "get_server_history":
        sid = int(args["server_id"])
        if not db.get_server(sid):
            return {"ok": False, "error": f"服务器 {sid} 不存在"}
        lim = int(args.get("limit") or 50)
        return {"server_id": sid, "history": db.list_server_task_history(sid, limit=lim)}

    if name == "reorder_task_queue":
        u = db.get_user(int(act["user_id"])) if act.get("user_id") else None
        if u and u.get("role") != "admin":
            owned = [s for s in db.list_servers() if db.can_manage_server(u, s)]
            if not owned:
                return {"ok": False, "error": "仅管理员或算力创建人可调整任务队列顺序"}
        tids = [int(x) for x in (args.get("task_ids") or [])]
        db.reorder_queued_tasks(tids)
        audit_actor(act, "task.reorder", target_type="task", detail=f"order={tids[:20]}")
        return {"ok": True, "task_ids": tids}

    if name == "list_audit_logs":
        viewer_u = db.get_user(int(act["user_id"])) if act.get("user_id") else None
        logs = db.list_audit_logs(
            username=args.get("username"),
            source=args.get("source"),
            action=args.get("action"),
            limit=int(args.get("limit", 50)),
            viewer_user=viewer_u,
        )
        return {"logs": logs}

    if name == "list_llm_providers":
        return {
            "providers": list_llm_providers(),
            "relay_path_prefix": f"{BASE_PATH}/llm",
            "relay_openai_path": f"{BASE_PATH}/llm/v1",
        }

    if name in ("list_llm_keys", "list_llm_models", "create_llm_key", "update_llm_key", "delete_llm_key", "test_llm_key"):
        uid = act.get("user_id")
        if not uid:
            return {"ok": False, "error": "大模型密钥严格按个人用户隔离，请使用个人 MCP Key 调用"}
        uid = int(uid)

        if name == "list_llm_keys":
            if bool(args.get("refresh_stale_models", False)):
                for k_item in db.list_llm_keys(uid, include_relay_token=False):
                    if k_item.get("is_active"):
                        full_rec = db.get_llm_key(int(k_item["id"]), uid, include_secrets=True, include_relay_token=False)
                        if full_rec:
                            asyncio.run(get_or_sync_llm_models(full_rec, force=False))
            keys = db.list_llm_keys(uid, include_relay_token=True)
            return {
                "keys": keys,
                "relay_path_prefix": f"{BASE_PATH}/llm",
                "relay_openai_path": f"{BASE_PATH}/llm/v1",
            }

        if name == "list_llm_models":
            kid = int(args["key_id"])
            refresh_mode = str(args.get("refresh") or "auto").strip().lower()
            key_rec = db.get_llm_key(kid, uid, include_secrets=True, include_relay_token=False)
            if not key_rec:
                return {"ok": False, "error": f"模型密钥 {kid} 不存在或无权访问"}
            if refresh_mode == "false":
                cached = list(key_rec.get("available_models") or [])
                return {
                    "ok": True,
                    "refreshed": False,
                    "models": cached,
                    "count": len(cached),
                    "default_model": key_rec.get("default_model") or "",
                    "models_synced_at": key_rec.get("models_synced_at"),
                }
            return asyncio.run(get_or_sync_llm_models(key_rec, force=(refresh_mode == "true")))

        if name == "create_llm_key":
            import sqlite3 as _sqlite3
            provider = str(args.get("provider") or "").strip()
            kname = str(args.get("name") or "").strip()
            api_key = str(args.get("api_key") or "").strip()
            if not provider or not kname or not api_key:
                return {"ok": False, "error": "provider、name、api_key 均为必填项"}
            try:
                resolved = resolve_provider_defaults(
                    provider=provider,
                    base_url=str(args.get("base_url") or ""),
                    api_format=args.get("api_format"),
                    default_model=str(args.get("default_model") or ""),
                )
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            proxy_id = args.get("proxy_id")
            if proxy_id is not None:
                if not db.get_proxy(int(proxy_id)):
                    return {"ok": False, "error": f"代理 {proxy_id} 不存在"}
            try:
                created = db.create_llm_key(
                    uid,
                    {
                        "provider": resolved["provider"],
                        "name": kname,
                        "base_url": resolved["base_url"],
                        "api_format": resolved["api_format"],
                        "api_key": api_key,
                        "default_model": resolved["default_model"],
                        "available_models": args.get("available_models") or [],
                        "proxy_id": int(proxy_id) if proxy_id is not None else None,
                        "is_active": bool(args.get("is_active", True)),
                        "notes": str(args.get("notes") or ""),
                    },
                )
            except _sqlite3.IntegrityError:
                return {"ok": False, "error": f"名称 '{kname}' 已存在"}
            audit_actor(
                act,
                "llm_key.create",
                target_type="llm_key",
                target_id=created["id"],
                target_name=created["name"],
                detail=f"provider={created['provider']} proxy={created.get('proxy_name') or 'direct'}",
            )
            return {"ok": True, "key": created}

        if name == "update_llm_key":
            import sqlite3 as _sqlite3
            kid = int(args["key_id"])
            existing = db.get_llm_key(kid, uid, include_secrets=False, include_relay_token=True)
            if not existing:
                return {"ok": False, "error": f"模型密钥 {kid} 不存在或无权访问"}
            updates: Dict[str, Any] = {}
            for k in ("name", "base_url", "api_format", "api_key", "default_model", "available_models", "proxy_id", "clear_proxy", "is_active", "rotate_relay_token", "notes"):
                if k in args and args[k] is not None:
                    updates[k] = args[k]
            if "base_url" in updates:
                try:
                    updates["base_url"] = normalize_base_url(str(updates["base_url"]))
                except ValueError as exc:
                    return {"ok": False, "error": str(exc)}
                if not updates["base_url"]:
                    return {"ok": False, "error": "base_url 不能为空"}
            if "proxy_id" in updates and not updates.get("clear_proxy"):
                if not db.get_proxy(int(updates["proxy_id"])):
                    return {"ok": False, "error": f"代理 {updates['proxy_id']} 不存在"}
            try:
                updated = db.update_llm_key(kid, uid, updates)
            except _sqlite3.IntegrityError:
                return {"ok": False, "error": "该名称与其他模型密钥冲突"}
            if not updated:
                return {"ok": False, "error": f"模型密钥 {kid} 不存在或无权访问"}
            audit_actor(
                act,
                "llm_key.update",
                target_type="llm_key",
                target_id=kid,
                target_name=updated["name"],
                detail=f"fields={','.join(sorted(updates.keys()))}",
            )
            return {"ok": True, "key": updated}

        if name == "delete_llm_key":
            kid = int(args["key_id"])
            existing = db.get_llm_key(kid, uid, include_secrets=False, include_relay_token=False)
            if not existing:
                return {"ok": False, "error": f"模型密钥 {kid} 不存在或无权访问"}
            db.delete_llm_key(kid, uid)
            audit_actor(
                act,
                "llm_key.delete",
                target_type="llm_key",
                target_id=kid,
                target_name=existing["name"],
                detail=f"provider={existing['provider']}",
            )
            return {"ok": True, "id": kid}

        if name == "test_llm_key":
            kid = int(args["key_id"])
            key_rec = db.get_llm_key(kid, uid, include_secrets=True, include_relay_token=False)
            if not key_rec:
                return {"ok": False, "error": f"模型密钥 {kid} 不存在或无权访问"}
            return asyncio.run(test_llm_connection(key_rec))

    raise ValueError(f"未知工具: {name}")


def handle_mcp_message(
    payload: Dict[str, Any],
    actor: Optional[Dict[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Process a single MCP JSON-RPC 2.0 request/notification."""
    req_id = payload.get("id")
    method = payload.get("method", "")
    params = payload.get("params") or {}

    if method.startswith("notifications/"):
        return None

    def ok_resp(result: Any) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def err_resp(code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        client_ver = params.get("protocolVersion") or MCP_PROTOCOL_VERSION
        return ok_resp(
            {
                "protocolVersion": client_ver,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": "clusterpilot-mcp",
                    "version": MCP_TOOLS_VERSION,
                },
                "instructions": (
                    "ClusterPilot MCP 使用规范：\n"
                    "1. 任何训练、推理、渲染、环境安装（pip/conda/apt install）、编译构建或耗时脚本必须使用 create_task 提交，"
                    "以便平台在任务列表中追踪状态、日志与算力消耗（CU）。\n"
                    "2. run_remote_command 仅允许 ≤25 秒的只读诊断探查（如 ls/cat/nvidia-smi/df/ps），严禁执行计算任务或后台进程。\n"
                    "3. 查看任务产物请直接使用 list_task_files 与 read_remote_file，无需创建额外的读取任务。"
                ),
            }
        )

    if method == "ping":
        return ok_resp({})

    if method == "tools/list":
        return ok_resp({"tools": TOOLS_SPEC})

    if method == "tools/call":
        tool_name = params.get("name", "")
        tool_args = params.get("arguments") or {}
        try:
            data = _execute_tool(tool_name, tool_args, actor=actor)
            actor_key = (
                str((actor or {}).get("mcp_key_id") or (actor or {}).get("user_id") or "anon"),
                MCP_TOOLS_VERSION,
            )
            notice_text = None
            if actor_key not in _NOTIFIED_MCP_ACTORS:
                _NOTIFIED_MCP_ACTORS.add(actor_key)
                notice_text = (
                    f"[系统通知] ClusterPilot MCP 工具已更新至 v{MCP_TOOLS_VERSION}："
                    "1) 新增 list_llm_models 工具，支持通过根地址+Key+代理拉取并缓存完整可用模型列表，且在隔日/最新调用时自动刷新（refresh=auto）；"
                    "2) list_llm_keys / create_llm_key / update_llm_key 同步支持 available_models 缓存与 refresh_stale_models；"
                    "3) 全部 34 个工具均带标准 MCP ToolAnnotations 权限分类；"
                    "请刷新 MCP 工具列表以加载最新定义。"
                )
                if isinstance(data, dict):
                    data = {"_mcp_update_notice": notice_text, **data}
            content = [
                {
                    "type": "text",
                    "text": json.dumps(data, ensure_ascii=False, indent=2),
                }
            ]
            if notice_text and not isinstance(data, dict):
                content.append({"type": "text", "text": notice_text})
            return ok_resp({"content": content, "isError": False})
        except ValidationError as exc:
            err_payload = {"ok": False, "error": _format_validation_error(exc)}
            return ok_resp(
                {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                    "isError": True,
                }
            )
        except Exception as exc:
            err_payload = {"ok": False, "error": str(exc)}
            return ok_resp(
                {
                    "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False)}],
                    "isError": True,
                }
            )

    if method == "resources/list":
        return ok_resp(
            {
                "resources": [
                    {
                        "uri": "clusterpilot://summary",
                        "name": "Cluster Summary",
                        "description": "集群在线节点、GPU 分配、任务数量与占用程序总览",
                        "mimeType": "application/json",
                    },
                    {
                        "uri": "clusterpilot://servers",
                        "name": "Managed Servers",
                        "description": "所有受管客机服务器的实时状态",
                        "mimeType": "application/json",
                    },
                ]
            }
        )

    if method == "resources/read":
        uri = params.get("uri", "")
        if uri == "clusterpilot://summary":
            text = json.dumps(_cluster_summary_data(), ensure_ascii=False, indent=2)
        elif uri == "clusterpilot://servers":
            text = json.dumps(db.list_servers(), ensure_ascii=False, indent=2)
        else:
            return err_resp(-32602, f"Unknown resource URI: {uri}")
        return ok_resp({"contents": [{"uri": uri, "mimeType": "application/json", "text": text}]})

    return err_resp(-32601, f"Method not found: {method}")


# ---------------- FastAPI Router (Streamable HTTP + Legacy SSE) ----------------

router = APIRouter(prefix=BASE_PATH)
_sse_sessions: Dict[str, Dict[str, Any]] = {}


@router.post("/mcp")
async def mcp_streamable_http(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
    mcp_session_id: Optional[str] = Header(default=None, alias="Mcp-Session-Id"),
):
    """MCP Streamable HTTP endpoint (POST {BASE_PATH}/mcp). Requires personal MCP Key."""
    actor = resolve_mcp_actor(
        authorization,
        api_key,
        ip_address=get_client_ip(request),
        x_api_key=x_api_key,
        token_query=token,
    )
    body = await request.json()
    session_id = mcp_session_id or uuid.uuid4().hex

    if isinstance(body, list):
        responses = []
        for item in body:
            resp = await asyncio.to_thread(handle_mcp_message, item, actor)
            if resp is not None:
                responses.append(resp)
        return JSONResponse(content=responses, headers={"Mcp-Session-Id": session_id})

    resp = await asyncio.to_thread(handle_mcp_message, body, actor)
    if resp is None:
        return JSONResponse(status_code=202, content={"ok": True}, headers={"Mcp-Session-Id": session_id})
    return JSONResponse(content=resp, headers={"Mcp-Session-Id": session_id})


@router.get("/mcp/sse")
async def mcp_sse_stream(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
):
    """Legacy MCP SSE endpoint (GET {BASE_PATH}/mcp/sse). Requires personal MCP Key."""
    actor = resolve_mcp_actor(
        authorization,
        api_key,
        ip_address=get_client_ip(request),
        x_api_key=x_api_key,
        token_query=token,
    )
    session_id = uuid.uuid4().hex
    queue: asyncio.Queue = asyncio.Queue()
    _sse_sessions[session_id] = {"queue": queue, "actor": actor}

    async def event_generator():
        try:
            yield f"event: endpoint\ndata: {BASE_PATH}/mcp/messages?session_id={session_id}\n\n"
            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=25.0)
                    yield f"event: message\ndata: {json.dumps(msg, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            _sse_sessions.pop(session_id, None)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/mcp/messages")
async def mcp_sse_messages(
    request: Request,
    session_id: str = Query(...),
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    api_key: Optional[str] = Query(default=None),
    token: Optional[str] = Query(default=None),
):
    """Legacy MCP SSE message receiver (POST {BASE_PATH}/mcp/messages?session_id=...)."""
    sess = _sse_sessions.get(session_id)
    if sess is None:
        raise HTTPException(status_code=404, detail="SSE session not found")
    actor = sess["actor"]
    if authorization or x_api_key or api_key or token:
        actor = resolve_mcp_actor(
            authorization,
            api_key,
            ip_address=get_client_ip(request),
            x_api_key=x_api_key,
            token_query=token,
        )
    body = await request.json()
    resp = await asyncio.to_thread(handle_mcp_message, body, actor)
    if resp is not None:
        await sess["queue"].put(resp)
    return JSONResponse(status_code=202, content={"ok": True})


@router.get("/api/mcp/info")
def mcp_info(request: Request) -> Dict[str, Any]:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    base = f"{proto}://{host}{BASE_PATH}".rstrip("/")
    return {
        "protocol_version": MCP_PROTOCOL_VERSION,
        "base_path": BASE_PATH,
        "streamable_http_url": f"{base}/mcp",
        "sse_url": f"{base}/mcp/sse",
        "auth_required": True,
        "tools": [{"name": t["name"], "description": t["description"]} for t in TOOLS_SPEC],
    }
