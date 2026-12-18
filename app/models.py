from __future__ import annotations

from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field


class OccupancyConfig(BaseModel):
    enabled: bool = True
    idle_threshold_seconds: int = Field(default=5, ge=0, le=86400)
    gpu_enabled: bool = True
    gpu_memory_ratio: float = Field(default=0.05, ge=0.0, le=0.95)
    gpu_util_target: int = Field(default=30, ge=5, le=95)
    gpu_indices: str = "auto"  # "auto" or comma-separated e.g. "0,1"
    cpu_enabled: bool = True
    cpu_cores: int = Field(default=2, ge=1, le=256)
    cpu_util_target: int = Field(default=25, ge=5, le=95)
    memory_mb: int = Field(default=512, ge=0, le=1048576)
    python_path: str = "python3"


class ServerCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    host: str = Field(..., min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(..., min_length=1, max_length=120)
    auth_type: str = Field(default="password", pattern="^(password|key)$")
    password: str = Field(default="")
    ssh_private_key: str = Field(default="")
    ssh_key_passphrase: str = Field(default="")
    work_dir: str = Field(default="~/clusterpilot_tasks", max_length=500)
    max_concurrent_tasks: int = Field(default=2, ge=1, le=64)
    release_at: Optional[float] = Field(default=None, description="服务器到期释放时间戳 (Unix seconds)，留空表示无期限")
    release_buffer_minutes: int = Field(default=10, ge=0, le=1440, description="到期前预留安全缓冲时间(分钟)")
    expiry_reminder_hours: Optional[List[float]] = None
    tags: List[str] = Field(default_factory=list)
    notes: str = ""
    proxy_id: Optional[int] = None
    use_proxy: bool = False
    proxy_url: str = Field(default="", max_length=500)
    occupancy_enabled: Optional[bool] = None
    occupancy_config: Optional[OccupancyConfig] = None
    group_ids: Optional[List[int]] = None


class ServerUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    host: Optional[str] = Field(default=None, min_length=1, max_length=255)
    port: Optional[int] = Field(default=None, ge=1, le=65535)
    username: Optional[str] = Field(default=None, min_length=1, max_length=120)
    auth_type: Optional[str] = Field(default=None, pattern="^(password|key)$")
    password: Optional[str] = None
    ssh_private_key: Optional[str] = None
    ssh_key_passphrase: Optional[str] = None
    clear_ssh_passphrase: bool = False
    work_dir: Optional[str] = Field(default=None, max_length=500)
    max_concurrent_tasks: Optional[int] = Field(default=None, ge=1, le=64)
    release_at: Optional[float] = None
    clear_release_at: bool = False
    release_buffer_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    expiry_reminder_hours: Optional[List[float]] = None
    tags: Optional[List[str]] = None
    notes: Optional[str] = None
    owner_user_id: Optional[int] = None
    group_ids: Optional[List[int]] = None
    proxy_id: Optional[int] = None
    clear_proxy: bool = False
    use_proxy: Optional[bool] = None
    proxy_url: Optional[str] = Field(default=None, max_length=500)
    occupancy_enabled: Optional[bool] = None
    occupancy_config: Optional[OccupancyConfig] = None
    group_ids: Optional[List[int]] = None


class ProxyCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    url: str = Field(..., min_length=3, max_length=500)
    username: str = Field(default="", max_length=120)
    password: str = Field(default="", max_length=256)
    notes: str = ""


class ProxyUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    url: Optional[str] = Field(default=None, min_length=3, max_length=500)
    username: Optional[str] = Field(default=None, max_length=120)
    password: Optional[str] = Field(default=None, max_length=256)
    clear_auth: bool = False
    notes: Optional[str] = None


class TaskCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200)
    command: str = Field(..., min_length=1)
    assign_mode: str = Field(default="auto", pattern="^(auto|manual|colab)$")
    server_id: Optional[int] = None
    colab_account_id: Optional[int] = None
    colab_accelerator: str = Field(default="T4", max_length=32)
    colab_high_mem: bool = False
    colab_auto_stop_minutes: int = Field(default=2, ge=0, le=1440)
    gpu_count: int = Field(default=1, ge=0, le=32)
    min_gpu_mem_mb: int = Field(default=0, ge=0, le=1048576)
    gpu_indices: str = ""
    cpu_cores: int = Field(default=1, ge=0, le=512)
    estimated_duration_minutes: int = Field(default=60, ge=0, le=525600, description="预计运行时长(分钟)，用于到期时间前调度匹配")
    priority: int = Field(default=5, ge=1, le=10)
    env_vars: Dict[str, str] = Field(default_factory=dict)
    notes: str = ""
    auto_start: bool = True


class TaskUpdate(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=200)
    command: Optional[str] = Field(default=None, min_length=1)
    assign_mode: Optional[str] = Field(default=None, pattern="^(auto|manual|colab)$")
    colab_account_id: Optional[int] = None
    colab_accelerator: Optional[str] = Field(default=None, max_length=32)
    colab_high_mem: Optional[bool] = None
    colab_auto_stop_minutes: Optional[int] = Field(default=None, ge=0, le=1440)
    server_id: Optional[int] = None
    gpu_count: Optional[int] = Field(default=None, ge=0, le=32)
    min_gpu_mem_mb: Optional[int] = Field(default=None, ge=0, le=1048576)
    gpu_indices: Optional[str] = None
    cpu_cores: Optional[int] = Field(default=None, ge=0, le=512)
    estimated_duration_minutes: Optional[int] = Field(default=None, ge=0, le=525600)
    priority: Optional[int] = Field(default=None, ge=1, le=10)
    env_vars: Optional[Dict[str, str]] = None
    notes: Optional[str] = None


class OccupancyActionRequest(BaseModel):
    action: str = Field(..., pattern="^(deploy|start|stop|restart)$")


class TaskControlRequest(BaseModel):
    action: str = Field(..., pattern="^(start|pause|resume|stop|restart)$")


# ---------------- Auth / Users / MCP Keys ----------------

class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=64)
    password: str = Field(..., min_length=1, max_length=256)


class RegisterRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64, pattern="^[a-zA-Z0-9_.-]+$")
    password: str = Field(..., min_length=4, max_length=256)
    display_name: str = Field(default="", max_length=120)


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64, pattern="^[a-zA-Z0-9_.-]+$")
    password: str = Field(..., min_length=4, max_length=256)
    display_name: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=255)
    role: str = Field(default="member", pattern="^(admin|member)$")
    group_ids: Optional[List[int]] = None


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=120)
    email: Optional[str] = Field(default=None, max_length=255)
    role: Optional[str] = Field(default=None, pattern="^(admin|member)$")
    is_active: Optional[bool] = None
    password: Optional[str] = Field(default=None, min_length=4, max_length=256)
    group_ids: Optional[List[int]] = None


class ChangePasswordRequest(BaseModel):
    old_password: str = Field(..., min_length=1)
    new_password: str = Field(..., min_length=4, max_length=256)


class McpKeyCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)


class McpKeyUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    expires_at: Optional[float] = Field(default=None)
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)
    clear_expiry: bool = Field(default=False)


# ---------------- LLM Provider Keys & Relay ----------------

class LlmKeyCreate(BaseModel):
    provider: str = Field(..., min_length=1, max_length=64)
    name: str = Field(..., min_length=1, max_length=120)
    base_url: str = Field(default="", max_length=500)
    api_format: Optional[str] = Field(default=None, pattern="^(openai|anthropic|gemini|custom)$")
    api_key: str = Field(..., min_length=1, max_length=2048)
    default_model: str = Field(default="", max_length=200)
    available_models: Optional[List[str]] = None
    proxy_id: Optional[int] = None
    is_active: bool = True
    notes: str = Field(default="", max_length=1000)


class LlmKeyUpdate(BaseModel):
    provider: Optional[str] = Field(default=None, min_length=1, max_length=64)
    name: Optional[str] = Field(default=None, min_length=1, max_length=120)
    base_url: Optional[str] = Field(default=None, max_length=500)
    api_format: Optional[str] = Field(default=None, pattern="^(openai|anthropic|gemini|custom)$")
    api_key: Optional[str] = Field(default=None, max_length=2048)
    default_model: Optional[str] = Field(default=None, max_length=200)
    available_models: Optional[List[str]] = None
    proxy_id: Optional[int] = None
    clear_proxy: bool = False
    is_active: Optional[bool] = None
    rotate_relay_token: bool = False
    notes: Optional[str] = Field(default=None, max_length=1000)


class LlmModelsFetchRequest(BaseModel):
    key_id: Optional[int] = None
    base_url: str = Field(default="", max_length=500)
    api_key: str = Field(default="", max_length=2048)
    api_format: str = Field(default="openai", pattern="^(openai|anthropic|gemini|custom)$")
    proxy_id: Optional[int] = None
