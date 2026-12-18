from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app import __version__
from app import database as db
from app.auth import (
    _extract_bearer,
    audit_web,
    get_current_user,
    require_admin,
)
from app.config import BASE_PATH, MONITOR_INTERVAL, SCHEDULER_INTERVAL, UPLOAD_DIR, ensure_dirs
from app.llm_gateway import (
    fetch_upstream_models,
    get_or_sync_llm_models,
    list_llm_providers,
    normalize_base_url,
    proxy_llm_request,
    resolve_provider_defaults,
    test_llm_connection,
)
from app.mcp_server import _cluster_summary_data, router as mcp_router
from app.models import (
    ChangePasswordRequest,
    LlmKeyCreate,
    LlmKeyUpdate,
    LlmModelsFetchRequest,
    LoginRequest,
    McpKeyCreateRequest,
    McpKeyUpdateRequest,
    OccupancyActionRequest,
    OccupancyConfig,
    ProxyCreate,
    ProxyUpdate,
    RegisterRequest,
    ServerCreate,
    ServerUpdate,
    TaskControlRequest,
    TaskCreate,
    TaskUpdate,
    UserCreateRequest,
    UserUpdateRequest,
)
from app.occupancy import (
    apply_occupancy_config_smoothly,
    deploy_occupier,
    ensure_worker_environment,
    get_bootstrap_logs,
    get_occupier_logs,
    start_occupier,
    stop_occupier,
)
from app.scheduler import (
    _check_server_deadline_fit,
    cleanup_task_files,
    control_task as sched_control_task,
    diagnose_unschedulable_task,
    dispatch_queued_tasks,
    get_task_logs as sched_get_task_logs,
    normalize_task_resources_from_command,
    poll_all_servers,
    poll_server,
)
from app.ssh_manager import generate_ed25519_keypair, load_private_key, ssh_manager
from app.ssh_session_mgr import http_ssh_mgr, kill_persistent_shell, open_persistent_shell
from app.ws_manager import build_cluster_snapshot, build_server_detail_snapshot, filter_snapshot_for_user, ws_manager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("clusterpilot")

STATIC_DIR = Path(__file__).resolve().parent / "static"


async def _monitor_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(poll_all_servers)
            await ws_manager.broadcast_state()
        except Exception:
            logger.exception("Monitor loop error")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=MONITOR_INTERVAL)
        except asyncio.TimeoutError:
            pass


async def _scheduler_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            dispatched = await asyncio.to_thread(dispatch_queued_tasks)
            if dispatched > 0:
                await ws_manager.broadcast_state()
        except Exception:
            logger.exception("Scheduler loop error")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCHEDULER_INTERVAL)
        except asyncio.TimeoutError:
            pass


@asynccontextmanager
async def lifespan(app: FastAPI):
    ensure_dirs()
    db.init_db()
    stop_event = asyncio.Event()
    bg_tasks: List[asyncio.Task] = []
    if os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
        bg_tasks.append(asyncio.create_task(_monitor_loop(stop_event)))
        bg_tasks.append(asyncio.create_task(_scheduler_loop(stop_event)))
    logger.info("ClusterPilot v%s started (BASE_PATH=%s)", __version__, BASE_PATH or "/")
    try:
        yield
    finally:
        stop_event.set()
        for t in bg_tasks:
            t.cancel()
        if bg_tasks:
            await asyncio.gather(*bg_tasks, return_exceptions=True)
        http_ssh_mgr.close_all()
        ssh_manager.close_all()


app = FastAPI(
    title="ClusterPilot - 多服务器训练任务管理平台",
    version=__version__,
    lifespan=lifespan,
    docs_url=f"{BASE_PATH}/docs",
    openapi_url=f"{BASE_PATH}/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

api_router = APIRouter(prefix=BASE_PATH)

if STATIC_DIR.exists():
    app.mount(f"{BASE_PATH}/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


if BASE_PATH:
    @app.get("/", include_in_schema=False)
    def root_redirect():
        return RedirectResponse(url=f"{BASE_PATH}/")


@api_router.get("", include_in_schema=False)
def serve_index_no_slash():
    if BASE_PATH:
        return RedirectResponse(url=f"{BASE_PATH}/")
    return serve_index()


@api_router.get("/", include_in_schema=False)
def serve_index():
    index_file = STATIC_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Frontend not found")
    return FileResponse(str(index_file))


@api_router.get("/api/health")
def health() -> Dict[str, Any]:
    return {"status": "ok", "version": __version__, "base_path": BASE_PATH}


# ---------------- WebSockets (Live State + Interactive Web SSH) ----------------

@api_router.websocket("/ws/live")
async def websocket_live(ws: WebSocket, token: str = Query(default="")):
    user = db.get_user_by_session_token(token)
    if not user:
        await ws.close(code=4401)
        return
    await ws_manager.connect(ws, user)
    try:
        await ws_manager.send_snapshot(ws)
        while True:
            msg = await ws.receive_json()
            mtype = msg.get("type")
            if mtype == "subscribe_server":
                sid = msg.get("server_id")
                ws_manager.set_subscribed_server(ws, int(sid) if sid is not None else None)
                if sid is not None:
                    await ws_manager.send_server_detail(ws, int(sid))
            elif mtype == "ping":
                await ws.send_json({"type": "pong", "ts": time.time()})
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        ws_manager.disconnect(ws)


@api_router.websocket("/ws/ssh/{server_id}")
async def websocket_ssh(
    ws: WebSocket,
    server_id: int,
    token: str = Query(default=""),
    cols: int = Query(default=120),
    rows: int = Query(default=32),
    session_key: str = Query(default=""),
):
    """Interactive Web SSH terminal over WebSocket bridged to persistent Paramiko PTY."""
    user = db.get_user_by_session_token(token)
    if not user:
        await ws.close(code=4401)
        return

    server = db.get_server(server_id, include_password=True)
    if not server:
        await ws.close(code=4404)
        return

    await ws.accept()
    db.record_audit_log(
        action="ssh.open",
        username=user["username"],
        user_id=user["id"],
        source="web",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail=f"host={server['host']}:{server['port']}",
        ip_address=ws.client.host if ws.client else "",
    )

    ssh_client = None
    channel = None
    try:
        ssh_client = await asyncio.to_thread(ssh_manager._connect, server)
        channel, is_persistent = await asyncio.to_thread(
            open_persistent_shell,
            ssh_client,
            session_key,
            cols,
            rows,
        )
        channel.settimeout(0.05)
        mode_note = "（断连自动恢复）" if is_persistent else ""
        await ws.send_json({
            "type": "status",
            "connected": True,
            "persistent": is_persistent,
            "message": f"已连接到 {server['username']}@{server['host']}:{server['port']}{mode_note}",
        })

        stop_reader = asyncio.Event()

        async def _pty_reader():
            last_ping = time.time()
            while not stop_reader.is_set():
                if channel.closed or channel.exit_status_ready():
                    try:
                        await ws.send_json({"type": "status", "connected": False, "message": "SSH 会话已结束"})
                    except Exception:
                        pass
                    break
                if channel.recv_ready():
                    data = await asyncio.to_thread(channel.recv, 4096)
                    if not data:
                        break
                    await ws.send_json({"type": "output", "data": data.decode("utf-8", errors="replace")})
                    last_ping = time.time()
                else:
                    if time.time() - last_ping > 20:
                        try:
                            await ws.send_json({"type": "ping"})
                        except Exception:
                            break
                        last_ping = time.time()
                    await asyncio.sleep(0.03)

        reader_task = asyncio.create_task(_pty_reader())
        try:
            while True:
                msg = await ws.receive_json()
                mtype = msg.get("type")
                if mtype == "input" and msg.get("data"):
                    await asyncio.to_thread(channel.send, msg["data"])
                elif mtype == "resize":
                    c = max(40, min(int(msg.get("cols", 120)), 300))
                    r = max(10, min(int(msg.get("rows", 32)), 120))
                    await asyncio.to_thread(channel.resize_pty, c, r)
        except WebSocketDisconnect:
            pass
        finally:
            stop_reader.set()
            reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
    except Exception as exc:
        try:
            await ws.send_json({"type": "error", "message": f"SSH 连接失败: {exc}"})
        except Exception:
            pass
    finally:
        if channel:
            try:
                channel.close()
            except Exception:
                pass
        if ssh_client:
            try:
                ssh_client.close()
            except Exception:
                pass


# ---------------- Auth ----------------

@api_router.post("/api/auth/login")
def login(payload: LoginRequest, request: Request) -> Dict[str, Any]:
    user = db.authenticate_user(payload.username.strip(), payload.password)
    if not user:
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    token = db.create_session(int(user["id"]))
    user["preferences"] = db.get_user_preferences(int(user["id"]))
    audit_web(user, "auth.login", target_type="user", target_id=user["id"], target_name=user["username"], request=request)
    return {"token": token, "user": user}


@api_router.post("/api/auth/register")
def register(_payload: RegisterRequest) -> Dict[str, Any]:
    raise HTTPException(status_code=403, detail="已关闭自助注册，请联系管理员创建账号")


@api_router.post("/api/auth/logout")
def logout(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    db.revoke_session(_extract_bearer(authorization))
    audit_web(user, "auth.logout", target_type="user", target_id=user["id"], target_name=user["username"], request=request)
    return {"ok": True}


@api_router.get("/api/auth/me")
def me(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    out = dict(user)
    out["preferences"] = db.get_user_preferences(int(user["id"]))
    return out


@api_router.get("/api/auth/preferences")
def get_my_preferences(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return {"preferences": db.get_user_preferences(int(user["id"]))}


@api_router.post("/api/auth/preferences")
def update_my_preferences(
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    return {"ok": True, "preferences": db.set_user_preferences(int(user["id"]), payload)}


@api_router.post("/api/auth/password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    ok, msg = db.change_user_password(int(user["id"]), payload.old_password, payload.new_password)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    audit_web(user, "auth.change_password", target_type="user", target_id=user["id"], target_name=user["username"], request=request)
    return {"ok": True, "message": msg}


# ---------------- Users (Admin) ----------------

@api_router.get("/api/users")
def list_users(_admin: Dict[str, Any] = Depends(require_admin)) -> List[Dict[str, Any]]:
    users = db.list_users()
    for u in users:
        u["group_ids"] = db.get_user_group_ids(int(u["id"]))
    return users


@api_router.post("/api/users")
def create_user(
    payload: UserCreateRequest,
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        created = db.create_user(
            username=payload.username.strip(),
            password=payload.password,
            display_name=payload.display_name.strip() or payload.username.strip(),
            role=payload.role,
            email=payload.email.strip(),
        )
        if payload.group_ids is not None:
            db.set_user_groups(int(created["id"]), payload.group_ids)
            created["group_ids"] = db.get_user_group_ids(int(created["id"]))
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"用户名 '{payload.username}' 已存在")
    audit_web(
        admin,
        "user.create",
        target_type="user",
        target_id=created["id"],
        target_name=created["username"],
        detail=f"role={created['role']}",
        request=request,
    )
    return created


@api_router.put("/api/users/{user_id}")
@api_router.post("/api/users/{user_id}/update")
def update_user(
    user_id: int,
    payload: UserUpdateRequest,
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    existing = db.get_user(user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")
    updates = payload.model_dump(exclude_unset=True)
    if "owner_user_id" in updates:
        if user.get("role") != "admin":
            updates.pop("owner_user_id", None)
        else:
            oid = updates.get("owner_user_id")
            if oid is not None:
                owner_u = db.get_user(int(oid))
                if not owner_u:
                    raise HTTPException(status_code=400, detail="指定的创建人用户不存在")
                updates["owner_user_id"] = int(owner_u["id"])
                updates["owner_username"] = owner_u["username"]
            else:
                updates["owner_user_id"] = None
                updates["owner_username"] = ""
    if int(admin["id"]) == user_id:
        if updates.get("is_active") is False:
            raise HTTPException(status_code=400, detail="不能禁用当前登录的管理员账号")
        if "role" in updates and updates["role"] != "admin":
            raise HTTPException(status_code=400, detail="不能将当前登录的管理员降级为普通成员")
    group_ids = updates.pop("group_ids", None)
    updated = db.update_user(user_id, updates)
    if group_ids is not None:
        db.set_user_groups(user_id, group_ids)
        if updated:
            updated["group_ids"] = db.get_user_group_ids(user_id)
    audit_web(
        admin,
        "user.update",
        target_type="user",
        target_id=user_id,
        target_name=existing["username"],
        detail=f"fields={','.join(k for k in updates.keys() if k != 'password')}",
        request=request,
    )
    return updated or existing


@api_router.delete("/api/users/{user_id}")
@api_router.post("/api/users/{user_id}/delete")
def delete_user(
    user_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    if int(admin["id"]) == user_id:
        raise HTTPException(status_code=400, detail="不能删除当前登录的管理员账号")
    existing = db.get_user(user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")
    db.delete_user(user_id)
    audit_web(
        admin,
        "user.delete",
        target_type="user",
        target_id=user_id,
        target_name=existing["username"],
        request=request,
    )
    return {"ok": True, "id": user_id}


# ---------------- Personal MCP Keys ----------------

@api_router.get("/api/mcp-keys")
def list_mcp_keys(
    all_users: bool = Query(default=False),
    user: Dict[str, Any] = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    if all_users and user.get("role") == "admin":
        return db.list_mcp_keys(user_id=None)
    return db.list_mcp_keys(user_id=int(user["id"]))


@api_router.post("/api/mcp-keys")
def create_mcp_key(
    payload: McpKeyCreateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    created = db.create_mcp_key(
        user_id=int(user["id"]),
        name=payload.name.strip(),
        expires_in_days=payload.expires_in_days,
    )
    audit_web(
        user,
        "mcp_key.create",
        target_type="mcp_key",
        target_id=created["id"],
        target_name=created["name"],
        detail=f"prefix={created['key_prefix']}",
        request=request,
    )
    return created


@api_router.patch("/api/mcp-keys/{key_id}")
@api_router.put("/api/mcp-keys/{key_id}")
@api_router.post("/api/mcp-keys/{key_id}/update")
def update_mcp_key(
    key_id: int,
    payload: McpKeyUpdateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    owner_filter = None if user.get("role") == "admin" else int(user["id"])
    new_name = payload.name.strip() if payload.name is not None else None
    if new_name is not None and not new_name:
        raise HTTPException(status_code=400, detail="密钥名称不能为空")

    update_expires_at = False
    new_expires_at: Optional[float] = None
    if payload.clear_expiry:
        update_expires_at = True
        new_expires_at = None
    elif payload.expires_at is not None:
        if payload.expires_at <= 0:
            raise HTTPException(status_code=400, detail="无效的过期时间")
        update_expires_at = True
        new_expires_at = float(payload.expires_at)
    elif payload.expires_in_days is not None:
        update_expires_at = True
        new_expires_at = time.time() + int(payload.expires_in_days) * 86400

    updated = db.update_mcp_key(
        key_id=key_id,
        user_id=owner_filter,
        name=new_name,
        expires_at=new_expires_at,
        update_expires_at=update_expires_at,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="MCP Key 不存在或无权限修改")

    detail_parts = []
    if new_name is not None:
        detail_parts.append(f"name={updated['name']}")
    if update_expires_at:
        detail_parts.append(f"expires_at={updated['expires_at'] if updated['expires_at'] is not None else 'never'}")
    audit_web(
        user,
        "mcp_key.update",
        target_type="mcp_key",
        target_id=key_id,
        target_name=updated["name"],
        detail=", ".join(detail_parts),
        request=request,
    )
    return updated


@api_router.delete("/api/mcp-keys/{key_id}")
@api_router.post("/api/mcp-keys/{key_id}/delete")
def delete_mcp_key(
    key_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    owner_filter = None if user.get("role") == "admin" else int(user["id"])
    deleted = db.delete_mcp_key(key_id, user_id=owner_filter)
    if not deleted:
        raise HTTPException(status_code=404, detail="MCP Key 不存在或无权限删除")
    audit_web(
        user,
        "mcp_key.delete",
        target_type="mcp_key",
        target_id=key_id,
        request=request,
    )
    return {"ok": True, "id": key_id}


# ---------------- Audit Logs ----------------

@api_router.get("/api/audit-logs")
def get_audit_logs(
    username: Optional[str] = Query(default=None),
    source: Optional[str] = Query(default=None),
    action: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    user: Dict[str, Any] = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    return db.list_audit_logs(username=username, source=source, action=action, limit=limit, offset=offset, viewer_user=user)


# ---------------- Cluster Summary & Global Occupancy ----------------

@api_router.get("/api/summary")
def cluster_summary(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user.get("role") == "admin":
        return _cluster_summary_data()
    return filter_snapshot_for_user(build_live_snapshot(), user)["summary"]


@api_router.get("/api/settings/occupancy")
def get_global_occupancy(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    return db.get_default_occupancy_config(user_id=int(user["id"]))


@api_router.put("/api/settings/occupancy")
@api_router.post("/api/settings/occupancy/update")
def update_global_occupancy(
    cfg: OccupancyConfig,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    res = db.set_default_occupancy_config(cfg.model_dump(), user_id=int(user["id"]))
    audit_web(
        user,
        "occupancy.update_defaults",
        target_type="settings",
        target_name="default_occupancy_config",
        detail=f"enabled={res['enabled']} gpu_mem={res['gpu_memory_ratio']} gpu_util={res['gpu_util_target']}%",
        request=request,
    )
    return res


# ---------------- Network Proxies ----------------

@api_router.get("/api/proxies")
def list_proxies_endpoint(_user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    return db.list_proxies()


@api_router.post("/api/proxies")
def create_proxy_endpoint(
    payload: ProxyCreate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    try:
        created = db.create_proxy(payload.model_dump())
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"代理名称 '{payload.name}' 已存在")
    audit_web(
        user,
        "proxy.create",
        target_type="proxy",
        target_id=created["id"],
        target_name=created["name"],
        detail=f"url={created['url']}",
        request=request,
    )
    return created


@api_router.put("/api/proxies/{proxy_id}")
@api_router.post("/api/proxies/{proxy_id}/update")
def update_proxy_endpoint(
    proxy_id: int,
    payload: ProxyUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_proxy(proxy_id)
    if not existing:
        raise HTTPException(status_code=404, detail="代理配置不存在")
    updates = payload.model_dump(exclude_unset=True)
    if "owner_user_id" in updates:
        if user.get("role") != "admin":
            updates.pop("owner_user_id", None)
        else:
            oid = updates.get("owner_user_id")
            if oid is not None:
                owner_u = db.get_user(int(oid))
                if not owner_u:
                    raise HTTPException(status_code=400, detail="指定的创建人用户不存在")
                updates["owner_user_id"] = int(owner_u["id"])
                updates["owner_username"] = owner_u["username"]
            else:
                updates["owner_user_id"] = None
                updates["owner_username"] = ""
    try:
        updated = db.update_proxy(proxy_id, updates)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="代理名称冲突")
    # Close SSH pools on servers using this proxy so they reconnect with new proxy URL
    for s in db.list_servers():
        if s.get("proxy_id") == proxy_id:
            ssh_manager.close_server(int(s["id"]))
    audit_web(
        user,
        "proxy.update",
        target_type="proxy",
        target_id=proxy_id,
        target_name=(updated or existing)["name"],
        detail=f"fields={','.join(updates.keys())}",
        request=request,
    )
    ws_manager.schedule_broadcast()
    return updated or existing


@api_router.delete("/api/proxies/{proxy_id}")
@api_router.post("/api/proxies/{proxy_id}/delete")
def delete_proxy_endpoint(
    proxy_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_proxy(proxy_id)
    if not existing:
        raise HTTPException(status_code=404, detail="代理配置不存在")
    for s in db.list_servers():
        if s.get("proxy_id") == proxy_id:
            ssh_manager.close_server(int(s["id"]))
    db.delete_proxy(proxy_id)
    audit_web(
        user,
        "proxy.delete",
        target_type="proxy",
        target_id=proxy_id,
        target_name=existing["name"],
        request=request,
    )
    ws_manager.schedule_broadcast()
    return {"ok": True, "id": proxy_id}


@api_router.post("/api/proxies/{proxy_id}/test")
async def test_proxy_endpoint(
    proxy_id: int,
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    import socket as _sock
    from urllib.parse import urlparse
    p = db.get_proxy(proxy_id)
    if not p:
        raise HTTPException(status_code=404, detail="代理配置不存在")
    raw = p["url"].strip()
    parsed = urlparse(raw if "://" in raw else "http://" + raw)
    host = parsed.hostname
    port = parsed.port or (1080 if (parsed.scheme or "").startswith("socks") else 8080)
    if not host:
        return {"ok": False, "message": f"无效代理地址: {raw}"}

    def _probe():
        t0 = time.perf_counter()
        s = _sock.create_connection((host, int(port)), timeout=5)
        s.close()
        return round((time.perf_counter() - t0) * 1000, 1)

    try:
        ms = await asyncio.to_thread(_probe)
        return {"ok": True, "message": f"代理端口可达 ({host}:{port}, {ms} ms)"}
    except Exception as exc:
        return {"ok": False, "message": f"代理连接失败 ({host}:{port}): {exc}"}


# ---------------- Servers ----------------

@api_router.get("/api/servers")
def list_servers(user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    servers = db.list_servers()
    vis = db.get_visible_server_ids_for_user(user)
    if vis is not None:
        servers = [s for s in servers if int(s["id"]) in vis]
    for s in servers:
        s["active_tasks"] = db.count_active_tasks_on_server(int(s["id"]))
        s["allocated_gpus"] = db.get_allocated_gpus_on_server(int(s["id"]))
    return servers


@api_router.post("/api/servers/reorder")
def reorder_servers_endpoint(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    raw_ids = payload.get("server_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="请提供有效的客机 ID 排序列表")
    try:
        ordered_ids = [int(x) for x in raw_ids]
    except Exception:
        raise HTTPException(status_code=400, detail="客机 ID 必须为整数")
    servers = db.reorder_servers(ordered_ids)
    audit_web(
        user,
        "server.reorder",
        target_type="server",
        detail=f"order={','.join(str(i) for i in ordered_ids)}",
        request=request,
    )
    ws_manager.schedule_broadcast()
    return {"ok": True, "servers": servers}


@api_router.post("/api/ssh/keygen")
async def generate_ssh_keypair_api(
    payload: Optional[Dict[str, Any]] = None,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    comment = str((payload or {}).get("comment") or f"{user['username']}@clusterpilot").strip()
    return generate_ed25519_keypair(comment=comment)


@api_router.post("/api/servers")
async def create_server(
    payload: ServerCreate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    if payload.auth_type == "key":
        if not (payload.ssh_private_key or "").strip():
            raise HTTPException(status_code=400, detail="密钥登录模式必须提供 SSH 私钥")
        try:
            load_private_key(payload.ssh_private_key, payload.ssh_key_passphrase)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    else:
        if not (payload.password or ""):
            raise HTTPException(status_code=400, detail="密码登录模式必须提供 SSH 密码")
    try:
        srv_data = payload.model_dump()
        group_ids = srv_data.pop("group_ids", None)
        srv_data["owner_user_id"] = int(user["id"])
        srv_data["owner_username"] = user["username"]
        server = db.create_server(srv_data)
        if user.get("role") == "admin" and group_ids is not None:
            db.set_server_groups(int(server["id"]), [int(g) for g in group_ids])
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"服务器名称 '{payload.name}' 已存在")
    audit_web(
        user,
        "server.create",
        target_type="server",
        target_id=server["id"],
        target_name=server["name"],
        detail=f"host={server['host']}:{server['port']} release_at={server.get('release_at') or '无期限'}",
        request=request,
    )
    full = db.get_server(int(server["id"]), include_password=True)
    if full and os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
        async def _probe_once():
            await asyncio.to_thread(poll_server, full)
            await ws_manager.broadcast_state()
        asyncio.create_task(_probe_once())
    ws_manager.schedule_broadcast()
    return server


@api_router.post("/api/servers/{server_id}/upload")
async def upload_files_to_server(
    server_id: int,
    request: Request,
    files: List[UploadFile] = File(...),
    remote_dir: str = Form(""),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    import posixpath
    import uuid as _uuid

    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if user.get("role") != "admin":
        vis = db.get_visible_server_ids_for_user(user)
        if vis is not None and server_id not in vis:
            raise HTTPException(status_code=403, detail="无权访问该算力节点")
    if not files:
        raise HTTPException(status_code=400, detail="请至少选择一个文件")

    target_dir = (remote_dir or "").strip() or (server.get("work_dir") or "~/clusterpilot_tasks")
    tmp_paths: List[str] = []
    staged: List[tuple[str, str, int]] = []
    try:
        for uf in files:
            raw_name = (uf.filename or "").strip()
            safe_name = os.path.basename(raw_name.replace("\\", "/"))
            if not safe_name or safe_name in (".", ".."):
                continue
            tmp_file = os.path.join(UPLOAD_DIR, f"srv_upload_{server_id}_{_uuid.uuid4().hex}_{safe_name}")
            size = 0
            with open(tmp_file, "wb") as out_f:
                while True:
                    chunk = await uf.read(1024 * 1024)
                    if not chunk:
                        break
                    out_f.write(chunk)
                    size += len(chunk)
            tmp_paths.append(tmp_file)
            staged.append((safe_name, tmp_file, size))

        if not staged:
            raise HTTPException(status_code=400, detail="没有有效的上传文件")

        def _do_upload() -> tuple[str, List[Dict[str, Any]]]:
            resolved_dir = ssh_manager.resolve_remote_path(server, target_dir)
            ssh_manager.ensure_remote_dir(server, resolved_dir)
            uploaded_list: List[Dict[str, Any]] = []
            for fname, lpath, fsize in staged:
                rpath = posixpath.join(resolved_dir, fname)
                ssh_manager.upload_file(server, lpath, rpath)
                uploaded_list.append({
                    "filename": fname,
                    "remote_path": rpath,
                    "size_bytes": fsize,
                })
            return resolved_dir, uploaded_list

        resolved_dir, uploaded_list = await asyncio.to_thread(_do_upload)
        audit_web(
            user,
            "server.upload",
            target_type="server",
            target_id=server_id,
            target_name=server["name"],
            detail=f"dir={resolved_dir}, count={len(uploaded_list)}, files={','.join(x['filename'] for x in uploaded_list[:5])}",
            request=request,
        )
        return {
            "ok": True,
            "server_id": server_id,
            "server_name": server["name"],
            "remote_dir": resolved_dir,
            "files": uploaded_list,
        }
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"上传失败: {exc}")
    finally:
        for p in tmp_paths:
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass


@api_router.get("/api/servers/{server_id}")
def get_server(server_id: int, _user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    server = db.get_server(server_id)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可配置空闲保活占用")
    server["active_tasks"] = db.count_active_tasks_on_server(server_id)
    server["allocated_gpus"] = db.get_allocated_gpus_on_server(server_id)
    server["history"] = db.get_metric_history(server_id, limit=60)
    return server


@api_router.put("/api/servers/{server_id}")
@api_router.post("/api/servers/{server_id}/update")
async def update_server(
    server_id: int,
    payload: ServerUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_server(server_id, include_password=True)
    if not existing:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, existing):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可修改此节点")
    updates = payload.model_dump(exclude_unset=True)
    if "owner_user_id" in updates:
        if user.get("role") != "admin":
            updates.pop("owner_user_id", None)
        else:
            oid = updates.get("owner_user_id")
            if oid is not None:
                owner_u = db.get_user(int(oid))
                if not owner_u:
                    raise HTTPException(status_code=400, detail="指定的创建人用户不存在")
                updates["owner_user_id"] = int(owner_u["id"])
                updates["owner_username"] = owner_u["username"]
            else:
                updates["owner_user_id"] = None
                updates["owner_username"] = ""
    target_auth = updates.get("auth_type") or existing.get("auth_type") or "password"
    if target_auth == "key":
        key_val = (updates.get("ssh_private_key") or "").strip() or (existing.get("ssh_private_key") or "").strip()
        if not key_val:
            raise HTTPException(status_code=400, detail="密钥登录模式必须提供 SSH 私钥")
        if (updates.get("ssh_private_key") or "").strip() or updates.get("ssh_key_passphrase") is not None or updates.get("clear_ssh_passphrase"):
            pass_val = "" if updates.get("clear_ssh_passphrase") else (
                updates.get("ssh_key_passphrase") if updates.get("ssh_key_passphrase") is not None else (existing.get("ssh_key_passphrase") or "")
            )
            try:
                load_private_key(key_val, pass_val)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
    # Only reset env_status if target machine identity (host/port/username) actually changed;
    # password or release_at changes do NOT require re-checking environment!
    endpoint_changed = any(
        k in updates and updates[k] != existing.get(k)
        for k in ("host", "port", "username")
    )
    if endpoint_changed:
        updates["env_status"] = "pending"
        updates["env_message"] = ""
    group_ids = updates.pop("group_ids", None)
    try:
        updated = db.update_server(server_id, updates)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="服务器名称冲突")
    if user.get("role") == "admin" and group_ids is not None:
        db.set_server_groups(server_id, [int(g) for g in group_ids])
    if any(k in updates for k in ("host", "port", "username", "auth_type", "password", "ssh_private_key", "ssh_key_passphrase", "clear_ssh_passphrase", "proxy_id", "clear_proxy", "use_proxy", "proxy_url")):
        ssh_manager.close_server(server_id)
    audit_web(
        user,
        "server.update",
        target_type="server",
        target_id=server_id,
        target_name=(updated or existing)["name"],
        detail=f"fields={','.join(k for k in updates.keys() if k != 'password')}",
        request=request,
    )
    # Dynamically re-evaluate queued tasks if lease deadline/buffer changed (e.g. server renewed!)
    if any(k in updates for k in ("release_at", "clear_release_at", "release_buffer_minutes")):
        if os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
            async def _recheck_queue():
                await asyncio.to_thread(dispatch_queued_tasks)
                await ws_manager.broadcast_state()
            asyncio.create_task(_recheck_queue())
    ws_manager.schedule_broadcast()
    return updated or existing


@api_router.delete("/api/servers/{server_id}")
@api_router.post("/api/servers/{server_id}/delete")
async def delete_server(
    server_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_server(server_id)
    if not existing:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, existing):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可删除此节点")
    ssh_manager.close_server(server_id)
    db.delete_server(server_id)
    audit_web(
        user,
        "server.delete",
        target_type="server",
        target_id=server_id,
        target_name=existing["name"] if existing else str(server_id),
        request=request,
    )
    ws_manager.schedule_broadcast()
    return {"ok": True, "id": server_id}


@api_router.post("/api/servers/{server_id}/test")
async def test_server(
    server_id: int,
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    ok, msg, latency_ms = await asyncio.to_thread(ssh_manager.test_connection, server)
    return {"ok": ok, "message": msg, "latency_ms": latency_ms}


@api_router.post("/api/servers/{server_id}/bootstrap")
async def bootstrap_server_env(
    server_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    ok, py_path, msg = await asyncio.to_thread(ensure_worker_environment, server, True)
    audit_web(
        user,
        "server.bootstrap_env",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail=f"ok={ok} python={py_path} {msg}",
        request=request,
    )
    await ws_manager.broadcast_state()
    return {"ok": ok, "python_path": py_path, "message": msg}


@api_router.get("/api/servers/{server_id}/bootstrap/logs")
async def bootstrap_server_logs(
    server_id: int,
    lines: int = Query(default=150, ge=10, le=2000),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    logs = await asyncio.to_thread(get_bootstrap_logs, server, lines)
    return {
        "ok": True,
        "env_status": server.get("env_status", "pending"),
        "env_message": server.get("env_message", ""),
        "logs": logs,
    }


@api_router.get("/api/servers/{server_id}/detail")
async def server_detail(
    server_id: int,
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    detail = await asyncio.to_thread(build_server_detail_snapshot, server_id)
    if not detail:
        raise HTTPException(status_code=404, detail="服务器不存在")
    return detail


@api_router.post("/api/servers/{server_id}/processes/{pid}/kill")
async def kill_server_process(
    server_id: int,
    pid: int,
    request: Request,
    force: bool = Query(default=False),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    ok, msg = await asyncio.to_thread(ssh_manager.kill_remote_process, server, pid, force)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    audit_web(
        user,
        "process.kill",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail=f"pid={pid} signal={'SIGKILL' if force else 'SIGTERM'}",
        request=request,
    )
    await ws_manager.broadcast_state()
    return {"ok": True, "message": msg}


# ---------------- Occupancy Control ----------------

@api_router.put("/api/servers/{server_id}/occupancy")
@api_router.post("/api/servers/{server_id}/occupancy/update")
async def update_server_occupancy(
    server_id: int,
    cfg: OccupancyConfig,
    request: Request,
    apply_now: bool = Query(default=False),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可配置空闲保活占用")
    updated = db.update_server(server_id, {"occupancy_config": cfg.model_dump()})
    msg = "占用参数已保存"
    if apply_now and updated:
        full = db.get_server(server_id, include_password=True)
        if full:
            async def _apply_bg():
                await asyncio.to_thread(apply_occupancy_config_smoothly, full)
                await ws_manager.broadcast_state()
            asyncio.create_task(_apply_bg())
            msg = "占用参数已保存，正在平滑热更新至客机守护进程"
    audit_web(
        user,
        "occupancy.configure",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail=f"enabled={cfg.enabled} gpu_mem={cfg.gpu_memory_ratio} gpu_util={cfg.gpu_util_target}%",
        request=request,
    )
    ws_manager.schedule_broadcast()
    return {"ok": True, "message": msg, "server": updated}


@api_router.post("/api/servers/{server_id}/occupancy/action")
async def occupancy_action(
    server_id: int,
    req: OccupancyActionRequest,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    if req.action == "deploy":
        ok, msg = await asyncio.to_thread(deploy_occupier, server, True)
    elif req.action == "start":
        ok, msg = await asyncio.to_thread(start_occupier, server, False)
    elif req.action == "stop":
        ok, msg = await asyncio.to_thread(stop_occupier, server)
    elif req.action == "restart":
        await asyncio.to_thread(stop_occupier, server)
        ok, msg = await asyncio.to_thread(start_occupier, server, False)
    else:
        raise HTTPException(status_code=400, detail="未知操作")
    audit_web(
        user,
        f"occupancy.{req.action}",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail=msg,
        request=request,
    )
    await ws_manager.broadcast_state()
    return {"ok": ok, "message": msg, "server": db.get_server(server_id)}


@api_router.get("/api/servers/{server_id}/occupancy/logs")
async def occupancy_logs(
    server_id: int,
    lines: int = Query(default=80, ge=10, le=2000),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    logs = await asyncio.to_thread(get_occupier_logs, server, lines)
    return {"ok": True, "logs": logs}


# ---------------- Tasks ----------------

def _save_upload_file(task_id: int, upload: UploadFile) -> tuple[str, str]:
    ensure_dirs()
    safe_name = os.path.basename(upload.filename or "script.py")
    dest_dir = UPLOAD_DIR / f"task_{task_id}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / safe_name
    content = upload.file.read()
    dest_path.write_bytes(content)
    return safe_name, str(dest_path)


def _validate_manual_deadline(server_id: Optional[int], estimated_duration_minutes: int) -> None:
    if not server_id:
        return
    srv = db.get_server(int(server_id))
    if not srv:
        raise HTTPException(status_code=404, detail="指定的目标客机不存在")
    fits, _ = _check_server_deadline_fit(srv, estimated_duration_minutes)
    if not fits:
        raise HTTPException(
            status_code=400,
            detail=f"客机「{srv['name']}」已到期或剩余可用时间不足以跑完预计 {estimated_duration_minutes} 分钟的任务，请更换客机或调整预计时长",
        )


@api_router.get("/api/tasks")
def list_tasks(
    status: Optional[str] = Query(default=None),
    server_id: Optional[int] = Query(default=None),
    user: Dict[str, Any] = Depends(get_current_user),
) -> List[Dict[str, Any]]:
    tasks = db.list_tasks(status=status, server_id=server_id)
    if user.get("role") != "admin":
        uid = int(user["id"])
        tasks = [t for t in tasks if int(t.get("created_by_user_id") or 0) == uid]
    servers_by_id = {int(s["id"]): s for s in db.list_servers()}
    users_by_id = {int(u["id"]): u for u in db.list_users()}
    now = time.time()
    for t in tasks:
        u = users_by_id.get(int(t.get("created_by_user_id") or 0))
        t["created_by_display_name"] = (u.get("display_name") or u.get("username")) if u else (t.get("created_by_username") or "")
        srv = servers_by_id.get(t["assigned_server_id"]) or servers_by_id.get(t["server_id"])
        t["server_name"] = srv["name"] if srv else (t.get("assigned_server_name") or "")
        t["server_release_at"] = srv.get("release_at") if srv else None
        deadline_risk = False
        if srv and srv.get("release_at") and t["status"] in ("running", "paused"):
            est_s = int(t.get("estimated_duration_minutes") or 0) * 60
            expected_end = (float(t["started_at"]) if t.get("started_at") else now) + est_s
            if expected_end > float(srv["release_at"]):
                deadline_risk = True
        t["deadline_risk"] = deadline_risk
    return tasks


@api_router.post("/api/tasks")
async def create_task_json(
    payload: TaskCreate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    if payload.assign_mode == "manual":
        if not payload.server_id:
            raise HTTPException(status_code=400, detail="手动分配模式必须指定目标服务器")
        _validate_manual_deadline(payload.server_id, payload.estimated_duration_minutes)
    elif payload.server_id is not None and not db.get_server(int(payload.server_id)):
        raise HTTPException(status_code=404, detail=f"指定的服务器 ID {payload.server_id} 不存在")
    data = payload.model_dump()
    warnings = normalize_task_resources_from_command(
        data,
        explicit_gpu_count=("gpu_count" in payload.model_fields_set),
    )
    data["created_by_user_id"] = user["id"]
    data["created_by_username"] = user["username"]
    task = db.create_task(data)
    audit_web(
        user,
        "task.create",
        target_type="task",
        target_id=task["id"],
        target_name=task["name"],
        detail=f"mode={task['assign_mode']} gpu={task['gpu_count']} est={task['estimated_duration_minutes']}m",
        request=request,
    )
    if task["status"] == "queued":
        if os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
            await asyncio.to_thread(dispatch_queued_tasks)
            task = db.get_task(int(task["id"])) or task
        if task["status"] == "queued":
            diag = diagnose_unschedulable_task(task)
            if diag:
                task = db.update_task(int(task["id"]), {"error_message": diag}) or task
                warnings.append(diag)
    ws_manager.schedule_broadcast()
    if warnings:
        task = dict(task)
        task["warnings"] = warnings
    return task


@api_router.post("/api/tasks/upload")
async def create_task_with_upload(
    request: Request,
    name: str = Form(...),
    command: str = Form(...),
    assign_mode: str = Form("auto"),
    server_id: Optional[str] = Form(None),
    colab_account_id: Optional[str] = Form(None),
    colab_accelerator: str = Form("T4"),
    colab_high_mem: bool = Form(False),
    colab_auto_stop_minutes: int = Form(2),
    gpu_count: int = Form(1),
    min_gpu_mem_mb: int = Form(0),
    gpu_indices: str = Form(""),
    cpu_cores: int = Form(1),
    estimated_duration_minutes: int = Form(60),
    priority: int = Form(5),
    env_vars_json: str = Form("{}"),
    notes: str = Form(""),
    auto_start: bool = Form(True),
    file: Optional[UploadFile] = File(None),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    parsed_sid = int(server_id) if server_id and server_id.strip().isdigit() else None
    parsed_colab_acc = int(colab_account_id) if colab_account_id and colab_account_id.strip().isdigit() else None
    if assign_mode == "manual":
        if not parsed_sid:
            raise HTTPException(status_code=400, detail="手动分配模式必须指定目标服务器")
        _validate_manual_deadline(parsed_sid, estimated_duration_minutes)
    try:
        env_vars = json.loads(env_vars_json) if env_vars_json.strip() else {}
        if not isinstance(env_vars, dict):
            env_vars = {}
    except Exception:
        raise HTTPException(status_code=400, detail="环境变量 JSON 格式无效")

    task_data = {
        "name": name,
        "command": command,
        "assign_mode": assign_mode,
        "server_id": parsed_sid if assign_mode == "manual" else None,
        "colab_account_id": parsed_colab_acc if assign_mode == "colab" else None,
        "colab_accelerator": (colab_accelerator or "T4").upper().strip() if assign_mode == "colab" else "",
        "colab_high_mem": bool(colab_high_mem) if assign_mode == "colab" else False,
        "colab_auto_stop_minutes": max(0, min(1440, int(colab_auto_stop_minutes))) if assign_mode == "colab" else 15,
        "gpu_count": gpu_count,
        "min_gpu_mem_mb": min_gpu_mem_mb,
        "gpu_indices": gpu_indices,
        "cpu_cores": cpu_cores,
        "estimated_duration_minutes": estimated_duration_minutes,
        "priority": priority,
        "env_vars": env_vars,
        "notes": notes,
        "auto_start": auto_start,
        "created_by_user_id": user["id"],
        "created_by_username": user["username"],
    }
    warnings = normalize_task_resources_from_command(task_data, explicit_gpu_count=(gpu_count != 1))
    task = db.create_task(task_data)
    if file and file.filename:
        fname, fpath = _save_upload_file(int(task["id"]), file)
        task = db.update_task(int(task["id"]), {"upload_filename": fname, "upload_path": fpath}) or task

    audit_web(
        user,
        "task.create",
        target_type="task",
        target_id=task["id"],
        target_name=task["name"],
        detail=f"mode={assign_mode} gpu={task['gpu_count']} est={estimated_duration_minutes}m file={task.get('upload_filename') or '无'}",
        request=request,
    )

    if task["status"] == "queued":
        if os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
            await asyncio.to_thread(dispatch_queued_tasks)
            task = db.get_task(int(task["id"])) or task
        if task["status"] == "queued":
            diag = diagnose_unschedulable_task(task)
            if diag:
                task = db.update_task(int(task["id"]), {"error_message": diag}) or task
                warnings.append(diag)
    ws_manager.schedule_broadcast()
    if warnings:
        task = dict(task)
        task["warnings"] = warnings
    return task


@api_router.get("/api/tasks/{task_id}")
def get_task(task_id: int, _user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@api_router.put("/api/tasks/{task_id}")
@api_router.post("/api/tasks/{task_id}/update")
async def update_task(
    task_id: int,
    payload: TaskUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_task(task_id)
    if not existing:
        raise HTTPException(status_code=404, detail="任务不存在")
    updates = payload.model_dump(exclude_unset=True)
    if "owner_user_id" in updates:
        if user.get("role") != "admin":
            updates.pop("owner_user_id", None)
        else:
            oid = updates.get("owner_user_id")
            if oid is not None:
                owner_u = db.get_user(int(oid))
                if not owner_u:
                    raise HTTPException(status_code=400, detail="指定的创建人用户不存在")
                updates["owner_user_id"] = int(owner_u["id"])
                updates["owner_username"] = owner_u["username"]
            else:
                updates["owner_user_id"] = None
                updates["owner_username"] = ""
    updated = db.update_task(task_id, updates)
    audit_web(
        user,
        "task.update",
        target_type="task",
        target_id=task_id,
        target_name=(updated or existing)["name"],
        detail=f"fields={','.join(updates.keys())}",
        request=request,
    )
    # Dynamically re-evaluate queued tasks when priority / resource requirements / target server change
    if updated and updated.get("status") == "queued" and any(
        k in updates for k in ("priority", "gpu_count", "min_gpu_mem_mb", "gpu_indices", "estimated_duration_minutes", "assign_mode", "server_id", "cpu_cores")
    ):
        if os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
            async def _recheck_task_queue():
                await asyncio.to_thread(dispatch_queued_tasks)
                await ws_manager.broadcast_state()
            asyncio.create_task(_recheck_task_queue())
    ws_manager.schedule_broadcast()
    return updated or existing


@api_router.post("/api/tasks/{task_id}/file")
def replace_task_file(
    task_id: int,
    request: Request,
    file: UploadFile = File(...),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_task(task_id)
    if not existing:
        raise HTTPException(status_code=404, detail="任务不存在")
    fname, fpath = _save_upload_file(task_id, file)
    updated = db.update_task(task_id, {"upload_filename": fname, "upload_path": fpath})
    audit_web(
        user,
        "task.upload_file",
        target_type="task",
        target_id=task_id,
        target_name=existing["name"],
        detail=f"file={fname}",
        request=request,
    )
    return updated or existing


@api_router.post("/api/tasks/{task_id}/control")
async def control_task_endpoint(
    task_id: int,
    req: TaskControlRequest,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_task(task_id)
    ok, msg = await asyncio.to_thread(sched_control_task, task_id, req.action)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    audit_web(
        user,
        f"task.{req.action}",
        target_type="task",
        target_id=task_id,
        target_name=existing["name"] if existing else str(task_id),
        detail=msg,
        request=request,
    )
    await ws_manager.broadcast_state()
    return {"ok": True, "message": msg, "task": db.get_task(task_id)}


@api_router.get("/api/tasks/{task_id}/logs")
async def task_logs(
    task_id: int,
    lines: int = Query(default=200, ge=10, le=5000),
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    ok, logs = await asyncio.to_thread(sched_get_task_logs, task_id, lines)
    if not ok:
        raise HTTPException(status_code=404, detail=logs)
    return {"ok": True, "logs": logs}


@api_router.delete("/api/tasks/{task_id}")
@api_router.post("/api/tasks/{task_id}/delete")
async def delete_task(
    task_id: int,
    request: Request,
    clean_remote: bool = Query(default=True),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="任务不存在")
    if task["status"] in ("running", "paused"):
        await asyncio.to_thread(sched_control_task, task_id, "stop")
    await asyncio.to_thread(cleanup_task_files, task, clean_remote)
    db.delete_task(task_id)
    audit_web(
        user,
        "task.delete",
        target_type="task",
        target_id=task_id,
        target_name=task["name"],
        request=request,
    )
    ws_manager.schedule_broadcast()
    return {"ok": True, "id": task_id}


# ---------------- SSE Persistent Push (works natively over IIS/HTTPS reverse proxy) ----------------

@api_router.get("/api/events/stream")
async def sse_events_stream(
    request: Request,
    token: str = Query(default=""),
):
    user = db.get_user_by_session_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="登录已失效")

    q = ws_manager.subscribe_sse(user=user)

    async def event_gen():
        try:
            # 2KB comment padding forces IIS ARR / reverse proxies to flush headers & stream immediately
            yield ":" + (" " * 2048) + "\n\n"
            snapshot = await asyncio.to_thread(build_cluster_snapshot)
            scoped = await asyncio.to_thread(filter_snapshot_for_user, snapshot, user)
            yield f"data: {json.dumps(scoped, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data_str = await asyncio.wait_for(q.get(), timeout=15.0)
                    yield f"data: {data_str}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            ws_manager.unsubscribe_sse(q)

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------- HTTP Fallback Web SSH (works through IIS / strict proxies) ----------------

@api_router.post("/api/ssh/sessions")
async def create_http_ssh_session(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server_id = int(payload.get("server_id") or 0)
    cols = int(payload.get("cols") or 120)
    rows = int(payload.get("rows") or 32)
    session_key = str(payload.get("session_key") or "").strip()
    server = db.get_server(server_id, include_password=True)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if not db.can_manage_server(user, server):
        raise HTTPException(status_code=403, detail="仅管理员或该算力创建人可控制空闲保活占用")
    try:
        sess = await asyncio.to_thread(http_ssh_mgr.create, server, int(user["id"]), cols, rows, session_key)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"SSH 连接失败: {exc}")
    audit_web(
        user,
        "ssh.open",
        target_type="server",
        target_id=server_id,
        target_name=server["name"],
        detail="mode=http-pty",
        request=request,
    )
    mode_note = "（断连自动恢复）" if getattr(sess, "persistent", False) else ""
    return {
        "session_id": sess.id,
        "server_id": server_id,
        "persistent": bool(getattr(sess, "persistent", False)),
        "message": f"已连接至 {server['name']} ({server['username']}@{server['host']}:{server['port']}) [HTTPS 代理模式]{mode_note}",
    }


@api_router.get("/api/ssh/sessions/{session_id}/poll")
async def poll_http_ssh_session(
    session_id: str,
    timeout: float = Query(default=1.2, ge=0.1, le=5.0),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sess = http_ssh_mgr.get(session_id, int(user["id"]))
    if not sess:
        return {"output": "", "closed": True, "error": "SSH 会话不存在或已关闭"}
    output, closed, err = await asyncio.to_thread(sess.poll, timeout)
    if closed:
        http_ssh_mgr.close(session_id, int(user["id"]))
    return {"output": output, "closed": closed, "error": err}


@api_router.post("/api/ssh/sessions/{session_id}/input")
async def write_http_ssh_session(
    session_id: str,
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sess = http_ssh_mgr.get(session_id, int(user["id"]))
    if not sess:
        raise HTTPException(status_code=404, detail="SSH 会话不存在或已关闭")
    data = str(payload.get("data") or "")
    if data:
        try:
            await asyncio.to_thread(sess.write, data)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@api_router.post("/api/ssh/sessions/{session_id}/resize")
async def resize_http_ssh_session(
    session_id: str,
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    sess = http_ssh_mgr.get(session_id, int(user["id"]))
    if not sess:
        return {"ok": False}
    cols = int(payload.get("cols") or 120)
    rows = int(payload.get("rows") or 32)
    await asyncio.to_thread(sess.resize, cols, rows)
    return {"ok": True}


@api_router.post("/api/ssh/sessions/{session_id}/close")
async def close_http_ssh_session(
    session_id: str,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    http_ssh_mgr.close(session_id, int(user["id"]))
    return {"ok": True}


@api_router.post("/api/ssh/persistent/kill")
async def kill_persistent_ssh_session(
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    server_id = int(payload.get("server_id") or 0)
    session_key = str(payload.get("session_key") or "").strip()
    server = db.get_server(server_id, include_password=True)
    if server and session_key:
        await asyncio.to_thread(kill_persistent_shell, server, session_key)
    return {"ok": True}


# ---------------- Built-in Google Colab Multi-Account & Runtime Management ----------------

def _persist_colab_token_cb(account_id: int, access_token: str, expires_at: float) -> None:
    db.update_colab_account(account_id, {"access_token": access_token, "token_expires_at": expires_at})


@api_router.get("/api/colab/oauth-url")
async def get_colab_oauth_url(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    from app.colab_manager import build_oauth_authorize_url
    return build_oauth_authorize_url()


@api_router.get("/api/colab/accounts")
async def list_colab_accounts_api(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    accounts = db.list_colab_accounts()
    vis = db.get_visible_colab_account_ids_for_user(user)
    if vis is not None:
        accounts = [a for a in accounts if int(a["id"]) in vis]
    users_by_id = {int(u["id"]): u for u in db.list_users()}
    for a in accounts:
        ou = users_by_id.get(int(a.get("owner_user_id") or 0))
        a["owner_display_name"] = (ou.get("display_name") or ou.get("username")) if ou else (a.get("owner_username") or "")
    return {"accounts": accounts}


@api_router.post("/api/colab/accounts")
async def bind_colab_account_api(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    from app.colab_manager import exchange_oauth_code, fetch_account_ccu

    code_or_url = str(payload.get("code_or_url") or "").strip()
    code_verifier = str(payload.get("code_verifier") or "").strip()
    proxy_id = int(payload["proxy_id"]) if payload.get("proxy_id") else None
    proxy_url = ""
    proxy_username = ""
    proxy_password = ""
    if proxy_id:
        p = db.get_proxy(proxy_id, include_password=True)
        if p:
            proxy_url = p["url"]
            proxy_username = p.get("username") or ""
            proxy_password = p.get("password") or ""
    try:
        tok_info = await asyncio.to_thread(
            exchange_oauth_code,
            code_or_url,
            proxy_url,
            proxy_username,
            proxy_password,
            code_verifier,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    tok_info["proxy_id"] = proxy_id
    tok_info["owner_user_id"] = int(user["id"])
    tok_info["owner_username"] = user["username"]
    acc = db.upsert_colab_account(tok_info)

    # Best-effort initial CCU balance sync
    full_acc = db.get_colab_account(int(acc["id"]), include_secrets=True)
    if full_acc:
        try:
            ccu = await asyncio.to_thread(fetch_account_ccu, full_acc, _persist_colab_token_cb)
            acc = db.update_colab_account(int(acc["id"]), {
                **ccu,
                "last_synced_at": time.time(),
                "last_error": "",
            }) or acc
        except Exception as exc:
            acc = db.update_colab_account(int(acc["id"]), {"last_error": str(exc)}) or acc

    audit_web(user, "colab.account.bind", target_type="colab", target_id=acc["id"], target_name=acc["email"], request=request)
    return {"account": acc}


@api_router.post("/api/colab/accounts/{account_id}/refresh")
async def refresh_colab_account_api(
    account_id: int,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    from app.colab_manager import fetch_account_ccu

    acc = db.get_colab_account(account_id, include_secrets=True)
    if not acc:
        raise HTTPException(status_code=404, detail="Colab 账号不存在")
    try:
        ccu = await asyncio.to_thread(fetch_account_ccu, acc, _persist_colab_token_cb)
        updated = db.update_colab_account(account_id, {
            **ccu,
            "last_synced_at": time.time(),
            "last_error": "",
        })
        return {"ok": True, "account": updated}
    except Exception as exc:
        db.update_colab_account(account_id, {"last_error": str(exc)})
        raise HTTPException(status_code=502, detail=str(exc))


@api_router.post("/api/colab/accounts/{account_id}/proxy")
async def update_colab_account_proxy_api(
    account_id: int,
    payload: Dict[str, Any],
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    pid = int(payload["proxy_id"]) if payload.get("proxy_id") else None
    updated = db.update_colab_account(account_id, {"clear_proxy": pid is None, "proxy_id": pid})
    if not updated:
        raise HTTPException(status_code=404, detail="Colab 账号不存在")
    return {"ok": True, "account": updated}


@api_router.post("/api/colab/accounts/{account_id}/delete")
async def delete_colab_account_api(
    account_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    acc = db.get_colab_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Colab 账号不存在")
    is_admin = user.get("role") == "admin"
    is_owner = acc.get("owner_user_id") is not None and int(acc["owner_user_id"]) == int(user["id"])
    if not is_admin and not is_owner:
        raise HTTPException(status_code=403, detail="仅管理员或创建人可移除该 Colab 账号")
    db.delete_colab_account(account_id)
    audit_web(user, "colab.account.delete", target_type="colab", target_id=account_id, target_name=acc["email"], request=request)
    return {"ok": True}


@api_router.post("/api/colab/provision")
async def provision_colab_server_api(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    from app.colab_manager import assign_colab_runtime, fetch_account_ccu

    acc_id_raw = payload.get("account_id")
    accounts = db.list_colab_accounts(include_secrets=True)
    if not accounts:
        raise HTTPException(status_code=400, detail="请先绑定至少一个 Google Colab 账号")

    if acc_id_raw and str(acc_id_raw) != "auto":
        acc = db.get_colab_account(int(acc_id_raw), include_secrets=True)
        if not acc:
            raise HTTPException(status_code=404, detail="指定的 Google 账号不存在")
    else:
        # Auto-pick account with highest Compute Units balance and fewest active assignments
        accounts.sort(key=lambda a: (float(a.get("current_balance") or 0), -int(a.get("assignments_count") or 0)), reverse=True)
        acc = accounts[0]

    accelerator = str(payload.get("accelerator") or "T4").upper().strip()
    high_mem = bool(payload.get("high_mem", False))
    auto_stop_minutes = max(0, min(1440, int(payload.get("auto_stop_minutes", 15))))
    name = str(payload.get("name") or f"colab-{accelerator.lower()}-{int(time.time()) % 10000}").strip()

    try:
        rt = await asyncio.to_thread(assign_colab_runtime, acc, accelerator, high_mem, _persist_colab_token_cb)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"分配 Colab 算力失败: {exc}")

    kp = generate_ed25519_keypair(comment=f"colab-{name}")
    occ_off = OccupancyConfig(enabled=False).model_dump()
    try:
        server = db.create_server({
            "name": name,
            "host": "colab-runtime",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            "ssh_private_key": kp["private_key"],
            "work_dir": "/content/clusterpilot_tasks",
            "proxy_id": acc.get("proxy_id"),
            "use_proxy": bool(acc.get("proxy_id")),
            "provider": "colab",
            "colab_account_id": int(acc["id"]),
            "colab_endpoint": rt["endpoint"],
            "colab_accelerator": rt["accelerator"],
            "colab_high_mem": rt["high_mem"],
            "colab_runtime_url": rt["proxy_url"],
            "colab_runtime_token": rt["proxy_token"],
            "colab_token_expires_at": rt["proxy_token_expires_at"],
            "colab_auto_stop_minutes": auto_stop_minutes,
            "owner_user_id": int(user["id"]),
            "owner_username": user["username"],
            "tags": ["Colab", rt["accelerator"]] + (["High-RAM"] if rt["high_mem"] else []),
            "notes": f"Google Colab ({acc['email']})",
            "occupancy_config": occ_off,
        })
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"服务器名称 '{name}' 已存在")

    # Best-effort refresh CCU balance
    try:
        ccu = await asyncio.to_thread(fetch_account_ccu, acc, _persist_colab_token_cb)
        db.update_colab_account(int(acc["id"]), {
            "current_balance": ccu["current_balance"],
            "consumption_rate_hourly": ccu["consumption_rate_hourly"],
            "assignments_count": ccu["assignments_count"],
            "last_synced_at": time.time(),
        })
    except Exception:
        pass

    audit_web(
        user,
        "colab.provision",
        target_type="server",
        target_id=server["id"],
        target_name=server["name"],
        detail=f"account={acc['email']} gpu={rt['accelerator']} high_mem={rt['high_mem']}",
        request=request,
    )
    full = db.get_server(int(server["id"]), include_password=True)
    if full and os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
        async def _probe_once():
            await asyncio.to_thread(poll_server, full)
            await ws_manager.broadcast_state()
        asyncio.create_task(_probe_once())
    ws_manager.schedule_broadcast()
    return {"ok": True, "server": server}


@api_router.post("/api/servers/{server_id}/colab/stop")
async def stop_colab_server_api(
    server_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    from app.colab_manager import unassign_colab_runtime

    srv = db.get_server(server_id, include_password=True)
    if not srv or srv.get("provider") != "colab":
        raise HTTPException(status_code=404, detail="非 Colab 实例或不存在")
    if not db.can_manage_server(user, srv):
        raise HTTPException(status_code=403, detail="仅管理员或该任务/实例创建人可释放此 Colab 实例")
    ep = (srv.get("colab_endpoint") or "").strip()
    acc = db.get_colab_account(int(srv["colab_account_id"]), include_secrets=True) if srv.get("colab_account_id") else None
    if ep and acc:
        try:
            await asyncio.to_thread(unassign_colab_runtime, acc, ep, _persist_colab_token_cb)
        except Exception as exc:
            logger.warning("Colab unassign warning for %s: %s", srv["name"], exc)
    ssh_manager.close_server(server_id)
    db.delete_server(server_id)
    audit_web(user, "colab.stop", target_type="server", target_id=server_id, target_name=srv["name"], request=request)
    ws_manager.schedule_broadcast()
    return {"ok": True, "deleted_id": server_id}


@api_router.post("/api/servers/{server_id}/colab/start")
async def start_colab_server_api(
    server_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    from app.colab_manager import assign_colab_runtime

    srv = db.get_server(server_id, include_password=True)
    if not srv or srv.get("provider") != "colab":
        raise HTTPException(status_code=404, detail="非 Colab 客机或不存在")
    acc = db.get_colab_account(int(srv["colab_account_id"]), include_secrets=True) if srv.get("colab_account_id") else None
    if not acc:
        raise HTTPException(status_code=400, detail="关联的 Google 账号已不存在")
    try:
        rt = await asyncio.to_thread(
            assign_colab_runtime,
            acc,
            srv.get("colab_accelerator") or "T4",
            bool(srv.get("colab_high_mem")),
            _persist_colab_token_cb,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"启动 Colab 实例失败: {exc}")
    updated = db.update_server(server_id, {
        "colab_endpoint": rt["endpoint"],
        "colab_runtime_url": rt["proxy_url"],
        "colab_runtime_token": rt["proxy_token"],
        "colab_token_expires_at": rt["proxy_token_expires_at"],
        "idle_since": time.time(),
        "last_error": "",
    })
    audit_web(user, "colab.start", target_type="server", target_id=server_id, target_name=srv["name"], request=request)
    full = db.get_server(server_id, include_password=True)
    if full and os.environ.get("CLUSTERPILOT_DISABLE_BG_LOOPS", "0") != "1":
        async def _probe_once():
            await asyncio.to_thread(poll_server, full)
            await ws_manager.broadcast_state()
        asyncio.create_task(_probe_once())
    ws_manager.schedule_broadcast()
    return {"ok": True, "server": updated}


# ---------------- Resource Groups, Server History, Queue Reorder & SMTP ----------------

@api_router.post("/api/colab/accounts/{account_id}/update")
async def update_colab_account_api(
    account_id: int,
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    acc = db.get_colab_account(account_id)
    if not acc:
        raise HTTPException(status_code=404, detail="Colab 账号不存在")
    is_admin = user.get("role") == "admin"
    is_owner = acc.get("owner_user_id") is not None and int(acc["owner_user_id"]) == int(user["id"])
    if not is_admin and not is_owner:
        raise HTTPException(status_code=403, detail="仅管理员或创建人可移除该 Colab 账号")
    is_admin = user.get("role") == "admin"
    is_owner = acc.get("owner_user_id") is not None and int(acc["owner_user_id"]) == int(user["id"])
    if not is_admin and not is_owner:
        raise HTTPException(status_code=403, detail="仅管理员或创建人可编辑该 Colab 账号")
    updates: Dict[str, Any] = {}
    if "proxy_id" in payload:
        updates["proxy_id"] = int(payload["proxy_id"]) if payload["proxy_id"] else None
    if is_admin and "owner_user_id" in payload:
        oid = payload.get("owner_user_id")
        if oid:
            ou = db.get_user(int(oid))
            if not ou:
                raise HTTPException(status_code=400, detail="指定的创建人用户不存在")
            updates["owner_user_id"] = int(ou["id"])
            updates["owner_username"] = ou["username"]
        else:
            updates["owner_user_id"] = None
            updates["owner_username"] = ""
    updated = db.update_colab_account_meta(account_id, updates)
    if is_admin and "group_ids" in payload and payload["group_ids"] is not None:
        db.set_colab_account_groups(account_id, [int(g) for g in payload["group_ids"]])
    audit_web(user, "colab.update", target_type="colab", target_id=account_id, target_name=acc.get("email", ""), request=request)
    ws_manager.schedule_broadcast()
    return {"ok": True, "account": updated}


@api_router.get("/api/resource-groups")
async def list_resource_groups_api(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    groups = db.list_resource_groups()
    if user.get("role") != "admin":
        uid = int(user["id"])
        groups = [g for g in groups if uid in (g.get("member_ids") or [])]
    return {"groups": groups}


@api_router.post("/api/resource-groups")
async def create_resource_group_api(
    payload: Dict[str, Any],
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail="资源组名称不能为空")
    try:
        grp = db.create_resource_group(
            name=name,
            description=str(payload.get("description") or ""),
            member_ids=[int(x) for x in (payload.get("member_ids") or [])],
            server_ids=[int(x) for x in (payload.get("server_ids") or [])],
            colab_account_ids=[int(x) for x in (payload.get("colab_account_ids") or [])],
            created_by_user_id=int(admin["id"]),
        )
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"资源组 '{name}' 已存在")
    audit_web(admin, "group.create", target_type="group", target_id=grp["id"], target_name=grp["name"], request=request)
    ws_manager.schedule_broadcast()
    return {"group": grp}


@api_router.post("/api/resource-groups/{group_id}/update")
async def update_resource_group_api(
    group_id: int,
    payload: Dict[str, Any],
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        grp = db.update_resource_group(group_id, payload)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="资源组名称冲突")
    if not grp:
        raise HTTPException(status_code=404, detail="资源组不存在")
    audit_web(admin, "group.update", target_type="group", target_id=group_id, target_name=grp["name"], request=request)
    ws_manager.schedule_broadcast()
    return {"group": grp}


@api_router.post("/api/resource-groups/{group_id}/delete")
async def delete_resource_group_api(
    group_id: int,
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    ok = db.delete_resource_group(group_id)
    if not ok:
        raise HTTPException(status_code=404, detail="资源组不存在")
    audit_web(admin, "group.delete", target_type="group", target_id=group_id, request=request)
    ws_manager.schedule_broadcast()
    return {"ok": True}


@api_router.get("/api/servers/{server_id}/history")
async def get_server_history_api(
    server_id: int,
    limit: int = Query(default=60, ge=1, le=300),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    srv = db.get_server(server_id)
    if not srv:
        raise HTTPException(status_code=404, detail="服务器不存在")
    return {"history": db.list_server_task_history(server_id, limit=limit)}


@api_router.post("/api/tasks/reorder")
async def reorder_tasks_api(
    payload: Dict[str, Any],
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    task_ids = [int(x) for x in (payload.get("task_ids") or [])]
    if not task_ids:
        return {"ok": True}
    # Admin or owners of the target servers may reorder queued tasks
    if user.get("role") != "admin":
        owned_sids = {int(s["id"]) for s in db.list_servers() if db.can_manage_server(user, s)}
        if not owned_sids:
            raise HTTPException(status_code=403, detail="仅管理员或算力创建人可调整任务队列顺序")
    db.reorder_queued_tasks(task_ids)
    audit_web(user, "task.reorder", target_type="task", detail=f"order={task_ids[:20]}", request=request)
    ws_manager.schedule_broadcast()
    return {"ok": True}


@api_router.get("/api/settings/smtp")
async def get_smtp_settings_api(_admin: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    return {"smtp": db.get_smtp_config(include_password=False)}


@api_router.post("/api/settings/smtp")
async def update_smtp_settings_api(
    payload: Dict[str, Any],
    request: Request,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    cfg = db.set_smtp_config(payload)
    audit_web(admin, "smtp.update", target_type="settings", detail=f"enabled={cfg['enabled']} host={cfg['host']}", request=request)
    return {"ok": True, "smtp": cfg}


@api_router.post("/api/settings/smtp/test")
async def test_smtp_settings_api(
    payload: Optional[Dict[str, Any]] = None,
    admin: Dict[str, Any] = Depends(require_admin),
) -> Dict[str, Any]:
    try:
        from app.mailer import send_email, _build_email_html
        to_email = str((payload or {}).get("to_email") or admin.get("email") or "").strip()
        if not to_email:
            raise HTTPException(status_code=400, detail="请先在当前管理员账号中填写邮箱，或指定测试收件邮箱")
        html_body = _build_email_html(
            badge_text="配置正常",
            badge_color="#059669",
            title="SMTP 邮件通知测试成功",
            subtitle="您的 ClusterPilot SMTP 邮件服务已配置完成，客机到期倒计时提醒将按各节点设置的阈值自动发送。",
            rows=[
                ("收件邮箱", to_email),
                ("触发管理员", admin.get("display_name") or admin.get("username") or "admin"),
                ("发送时间", time.strftime("%Y-%m-%d %H:%M:%S")),
            ],
            footer_note="如需修改发件服务器或发件人名称，请在「用户管理 -> SMTP 邮件通知配置」中调整。",
        )
        ok, msg = await asyncio.to_thread(
            send_email,
            [to_email],
            "[ClusterPilot] SMTP 邮件通知测试",
            "您好，这是一封来自 ClusterPilot 的测试邮件，说明您的 SMTP 邮件到期提醒配置已生效。",
            html_body,
        )
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        return {"ok": True, "message": msg}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"发送测试邮件失败: {exc}")


# ---------------- LLM Provider Keys & Relay Gateway ----------------

@api_router.get("/api/llm/providers")
def list_llm_providers_api(
    request: Request,
    _user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    origin = str(request.base_url).rstrip("/")
    relay_root = f"{origin}{BASE_PATH}/llm"
    return {
        "providers": list_llm_providers(),
        "relay_root_url": relay_root,
        "relay_openai_base_url": f"{relay_root}/v1",
    }


@api_router.get("/api/llm/keys")
def list_llm_keys_api(user: Dict[str, Any] = Depends(get_current_user)) -> List[Dict[str, Any]]:
    return db.list_llm_keys(int(user["id"]), include_relay_token=True)


@api_router.post("/api/llm/keys")
def create_llm_key_api(
    payload: LlmKeyCreate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    try:
        resolved = resolve_provider_defaults(
            provider=payload.provider,
            base_url=payload.base_url,
            api_format=payload.api_format,
            default_model=payload.default_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    if payload.proxy_id is not None:
        if not db.get_proxy(int(payload.proxy_id)):
            raise HTTPException(status_code=400, detail="所选代理配置不存在")

    data = {
        "provider": resolved["provider"],
        "name": payload.name,
        "base_url": resolved["base_url"],
        "api_format": resolved["api_format"],
        "api_key": payload.api_key,
        "default_model": resolved["default_model"],
        "available_models": payload.available_models or [],
        "proxy_id": payload.proxy_id,
        "is_active": payload.is_active,
        "notes": payload.notes,
    }
    try:
        created = db.create_llm_key(int(user["id"]), data)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail=f"名称 '{payload.name}' 已存在，请使用其他名称")

    audit_web(
        user,
        "llm_key.create",
        target_type="llm_key",
        target_id=created["id"],
        target_name=created["name"],
        detail=f"provider={created['provider']} proxy={created.get('proxy_name') or 'direct'}",
        request=request,
    )
    return created


@api_router.put("/api/llm/keys/{key_id}")
@api_router.post("/api/llm/keys/{key_id}/update")
def update_llm_key_api(
    key_id: int,
    payload: LlmKeyUpdate,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_llm_key(key_id, int(user["id"]), include_secrets=False, include_relay_token=True)
    if not existing:
        raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")

    updates = payload.model_dump(exclude_unset=True)
    if "base_url" in updates and updates["base_url"] is not None:
        try:
            updates["base_url"] = normalize_base_url(updates["base_url"])
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        if not updates["base_url"]:
            raise HTTPException(status_code=400, detail="接口地址 Base URL 不能为空")

    if "proxy_id" in updates and updates["proxy_id"] is not None and not updates.get("clear_proxy"):
        if not db.get_proxy(int(updates["proxy_id"])):
            raise HTTPException(status_code=400, detail="所选代理配置不存在")

    try:
        updated = db.update_llm_key(key_id, int(user["id"]), updates)
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="该名称与其他模型密钥冲突")

    if not updated:
        raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")

    audit_web(
        user,
        "llm_key.update",
        target_type="llm_key",
        target_id=key_id,
        target_name=updated["name"],
        detail=f"fields={','.join(sorted(updates.keys()))}",
        request=request,
    )
    return updated


@api_router.delete("/api/llm/keys/{key_id}")
@api_router.post("/api/llm/keys/{key_id}/delete")
def delete_llm_key_api(
    key_id: int,
    request: Request,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    existing = db.get_llm_key(key_id, int(user["id"]), include_secrets=False, include_relay_token=False)
    if not existing:
        raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")
    db.delete_llm_key(key_id, int(user["id"]))
    audit_web(
        user,
        "llm_key.delete",
        target_type="llm_key",
        target_id=key_id,
        target_name=existing["name"],
        detail=f"provider={existing['provider']}",
        request=request,
    )
    return {"ok": True, "id": key_id}


@api_router.post("/api/llm/keys/{key_id}/test")
async def test_llm_key_api(
    key_id: int,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    key_rec = db.get_llm_key(key_id, int(user["id"]), include_secrets=True, include_relay_token=False)
    if not key_rec:
        raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")
    return await test_llm_connection(key_rec)


@api_router.get("/api/llm/keys/{key_id}/models")
async def get_llm_key_models_api(
    key_id: int,
    refresh: str = Query(default="auto", pattern="^(auto|true|false)$"),
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    key_rec = db.get_llm_key(key_id, int(user["id"]), include_secrets=True, include_relay_token=False)
    if not key_rec:
        raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")
    if refresh == "false":
        cached = list(key_rec.get("available_models") or [])
        return {
            "ok": True,
            "refreshed": False,
            "models": cached,
            "count": len(cached),
            "default_model": key_rec.get("default_model") or "",
            "models_synced_at": key_rec.get("models_synced_at"),
        }
    return await get_or_sync_llm_models(key_rec, force=(refresh == "true"))


@api_router.post("/api/llm/models/fetch")
async def fetch_llm_models_api(
    payload: LlmModelsFetchRequest,
    user: Dict[str, Any] = Depends(get_current_user),
) -> Dict[str, Any]:
    base_url = (payload.base_url or "").strip()
    api_key = (payload.api_key or "").strip()
    api_format = (payload.api_format or "openai").strip().lower()
    proxy_id = payload.proxy_id
    saved_key: Optional[Dict[str, Any]] = None

    if payload.key_id is not None:
        saved_key = db.get_llm_key(int(payload.key_id), int(user["id"]), include_secrets=True, include_relay_token=False)
        if not saved_key:
            raise HTTPException(status_code=404, detail="模型密钥不存在或无权访问")
        if not base_url:
            base_url = saved_key["base_url"]
        if not api_key:
            api_key = saved_key["api_key"]
        if not payload.api_format:
            api_format = saved_key.get("api_format") or "openai"

    proxy_url = ""
    proxy_username = ""
    proxy_password = ""
    proxy_name = ""
    if proxy_id is not None:
        px = db.get_proxy(int(proxy_id), include_password=True)
        if not px:
            raise HTTPException(status_code=400, detail="所选代理配置不存在")
        proxy_url = px.get("url") or ""
        proxy_username = px.get("username") or ""
        proxy_password = px.get("password") or ""
        proxy_name = px.get("name") or ""

    res = await fetch_upstream_models(
        base_url=base_url,
        api_key=api_key,
        api_format=api_format,
        proxy_url=proxy_url,
        proxy_username=proxy_username,
        proxy_password=proxy_password,
        proxy_name=proxy_name,
    )
    if res.get("ok") and saved_key is not None:
        db.save_llm_key_models(int(saved_key["id"]), int(user["id"]), res.get("models") or [])
    return res


@api_router.api_route(
    "/llm/{subpath:path}",
    methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def llm_relay_gateway(subpath: str, request: Request):
    return await proxy_llm_request(request, subpath)


app.include_router(api_router)
app.include_router(mcp_router)
