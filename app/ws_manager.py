from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Set

from fastapi import WebSocket

from app import database as db
from app.mcp_server import _cluster_summary_data
from app.ssh_manager import ssh_manager

logger = logging.getLogger("clusterpilot.ws")


def build_cluster_snapshot() -> Dict[str, Any]:
    servers = db.list_servers()
    groups = db.list_resource_groups()
    srv_groups: Dict[int, List[int]] = {}
    for g in groups:
        gid = int(g["id"])
        for sid in g.get("server_ids") or []:
            srv_groups.setdefault(int(sid), []).append(gid)

    tasks = db.list_tasks()
    now = time.time()

    active_by_srv: Dict[int, List[Dict[str, Any]]] = {}
    queued_manual_by_srv: Dict[int, List[Dict[str, Any]]] = {}
    queued_auto: List[Dict[str, Any]] = []
    for t in tasks:
        if t["status"] in ("uploading", "running", "paused") and t.get("assigned_server_id"):
            est_s = int(t.get("estimated_duration_minutes") or 0) * 60
            eta_rem = None
            if est_s > 0 and t.get("started_at"):
                eta_rem = int(float(t["started_at"]) + est_s - now)
            active_by_srv.setdefault(int(t["assigned_server_id"]), []).append({
                "id": t["id"],
                "name": t["name"],
                "status": t["status"],
                "created_by_username": t.get("created_by_username") or "-",
                "started_at": t.get("started_at"),
                "estimated_duration_minutes": int(t.get("estimated_duration_minutes") or 0),
                "eta_remaining_seconds": eta_rem,
            })
        elif t["status"] == "queued":
            if t.get("assign_mode") == "manual" and t.get("server_id"):
                queued_manual_by_srv.setdefault(int(t["server_id"]), []).append(t)
            elif t.get("assign_mode") == "auto":
                queued_auto.append(t)

    servers_by_id: Dict[int, Dict[str, Any]] = {}
    for s in servers:
        sid = int(s["id"])
        s["active_tasks"] = db.count_active_tasks_on_server(sid)
        s["allocated_gpus"] = db.get_allocated_gpus_on_server(sid)
        s["group_ids"] = srv_groups.get(sid, [])
        s["occupying_tasks"] = active_by_srv.get(sid, [])
        q_list = queued_manual_by_srv.get(sid, []) + (queued_auto if s.get("provider") != "colab" else [])
        s["queued_count"] = len(q_list)
        s["queued_total_est_minutes"] = sum(int(q.get("estimated_duration_minutes") or 0) for q in q_list)
        servers_by_id[sid] = s

    for t in tasks:
        srv = servers_by_id.get(t["assigned_server_id"]) or servers_by_id.get(t["server_id"])
        t["server_name"] = srv["name"] if srv else ""
        t["server_release_at"] = srv.get("release_at") if srv else None
        deadline_risk = False
        if srv and srv.get("release_at") and t["status"] in ("running", "paused"):
            est_s = int(t.get("estimated_duration_minutes") or 0) * 60
            expected_end = (float(t["started_at"]) if t.get("started_at") else now) + est_s
            if expected_end > float(srv["release_at"]):
                deadline_risk = True
        t["deadline_risk"] = deadline_risk

    return {
        "type": "state",
        "ts": now,
        "summary": _cluster_summary_data(),
        "servers": servers,
        "tasks": tasks,
        "resource_groups": groups,
    }


def build_server_detail_snapshot(server_id: int) -> Optional[Dict[str, Any]]:
    server = db.get_server(server_id, include_password=True)
    if not server:
        return None
    history = db.get_metric_history(server_id, limit=60)
    processes: List[Dict[str, Any]] = []
    proc_error = ""
    if server.get("status") == "online":
        try:
            processes = ssh_manager.probe_top_processes(server, limit=35)
        except Exception as exc:
            proc_error = str(exc)

    # Tag processes belonging to managed tasks (including child & grandchild processes via pgid/ppid) or occupier
    tasks = db.list_tasks(server_id=server_id)
    active_tasks = [t for t in tasks if t.get("pid") and t["status"] in ("running", "paused")]
    task_by_pid = {int(t["pid"]): t for t in active_tasks}
    task_by_pgid = {int(t.get("pgid") or t["pid"]): t for t in active_tasks}
    ppid_map = {int(p["pid"]): int(p.get("ppid") or 0) for p in processes}
    pgid_map = {int(p["pid"]): int(p.get("pgid") or 0) for p in processes}

    def _find_owning_task(pid: int, pgid: int, cmd: str) -> Optional[Dict[str, Any]]:
        if pid in task_by_pid:
            return task_by_pid[pid]
        if pgid and pgid in task_by_pgid:
            return task_by_pgid[pgid]
        # Walk up parent chain in case a child called setsid/new process group (e.g. VLLM::EngineCore)
        cur = ppid_map.get(pid, 0)
        seen: Set[int] = {pid}
        for _ in range(12):
            if not cur or cur in seen:
                break
            seen.add(cur)
            if cur in task_by_pid:
                return task_by_pid[cur]
            cur_pgid = pgid_map.get(cur, 0)
            if cur_pgid and cur_pgid in task_by_pgid:
                return task_by_pgid[cur_pgid]
            cur = ppid_map.get(cur, 0)
        for t in active_tasks:
            rdir = (t.get("remote_dir") or "").strip()
            if rdir and rdir in cmd:
                return t
        return None

    occ_pid = int(server["occupancy_pid"]) if server.get("occupancy_pid") else None
    task_live_usage: Dict[int, Dict[str, Any]] = {}
    for p in processes:
        pid = int(p["pid"])
        ppid = int(p.get("ppid") or 0)
        pgid = int(p.get("pgid") or 0)
        cmd = p.get("command", "")
        owner_task = _find_owning_task(pid, pgid, cmd)
        if owner_task:
            tid = int(owner_task["id"])
            p["tag"] = f"训练任务 #{tid}"
            agg = task_live_usage.setdefault(tid, {"cpu_percent": 0.0, "rss_mb": 0.0, "gpu_mem_mb": 0, "process_count": 0})
            agg["cpu_percent"] = round(agg["cpu_percent"] + float(p.get("cpu_percent") or 0.0), 1)
            agg["rss_mb"] = round(agg["rss_mb"] + float(p.get("rss_mb") or 0.0), 1)
            agg["gpu_mem_mb"] += int(p.get("gpu_mem_mb") or 0)
            agg["process_count"] += 1
        elif occ_pid and (pid == occ_pid or pgid == occ_pid or ppid == occ_pid):
            p["tag"] = "空闲占用程序"
        elif "occupy_worker.py" in cmd:
            p["tag"] = "空闲占用程序"
        else:
            p["tag"] = ""

    # Sync live process-tree totals back to active tasks if DB usage was empty/stale
    now_ts = time.time()
    for t in active_tasks:
        tid = int(t["id"])
        agg = task_live_usage.get(tid)
        if agg and (agg["gpu_mem_mb"] > 0 or agg["rss_mb"] > 0 or agg["cpu_percent"] > 0):
            cur_ru = t.get("resource_usage") or {}
            if not cur_ru or (cur_ru.get("gpu_mem_mb", 0) == 0 and agg["gpu_mem_mb"] > 0) or (cur_ru.get("rss_mb", 0) == 0 and agg["rss_mb"] > 0):
                db.update_task(
                    tid,
                    {
                        "resource_usage": {
                            "cpu_percent": agg["cpu_percent"],
                            "rss_mb": agg["rss_mb"],
                            "gpu_mem_mb": agg["gpu_mem_mb"],
                            "elapsed": cur_ru.get("elapsed", ""),
                            "process_count": agg["process_count"],
                            "updated_at": now_ts,
                        }
                    },
                )

    safe_server = db.get_server(server_id)
    if safe_server:
        safe_server["active_tasks"] = db.count_active_tasks_on_server(server_id)
        safe_server["allocated_gpus"] = db.get_allocated_gpus_on_server(server_id)

    return {
        "type": "server_detail",
        "ts": time.time(),
        "server_id": server_id,
        "server": safe_server,
        "history": history,
        "processes": processes,
        "proc_error": proc_error,
        "task_history": db.list_server_task_history(server_id, limit=60),
    }


class LiveConnectionManager:
    def __init__(self) -> None:
        self._connections: Dict[WebSocket, Dict[str, Any]] = {}
        self._sse_queues: Set[asyncio.Queue] = set()

    def subscribe_sse(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=8)
        self._sse_queues.add(q)
        return q

    def unsubscribe_sse(self, q: asyncio.Queue) -> None:
        self._sse_queues.discard(q)

    def _push_sse(self, data_str: str) -> None:
        for q in list(self._sse_queues):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(data_str)
            except Exception:
                self._sse_queues.discard(q)

    async def connect(self, ws: WebSocket, user: Dict[str, Any]) -> None:
        await ws.accept()
        self._connections[ws] = {"user": user, "subscribed_server_id": None}

    def disconnect(self, ws: WebSocket) -> None:
        self._connections.pop(ws, None)

    def set_subscribed_server(self, ws: WebSocket, server_id: Optional[int]) -> None:
        meta = self._connections.get(ws)
        if meta is not None:
            meta["subscribed_server_id"] = server_id

    async def send_snapshot(self, ws: WebSocket) -> None:
        payload = await asyncio.to_thread(build_cluster_snapshot)
        await ws.send_json(payload)

    async def send_server_detail(self, ws: WebSocket, server_id: int) -> None:
        detail = await asyncio.to_thread(build_server_detail_snapshot, server_id)
        if detail:
            await ws.send_json(detail)

    def schedule_broadcast(self) -> None:
        """Fire-and-forget state broadcast so HTTP endpoints return immediately without waiting on WS/SSH."""
        if not self._connections and not self._sse_queues:
            return
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self.broadcast_state())
        except RuntimeError:
            pass

    async def broadcast_state(self) -> None:
        if not self._connections and not self._sse_queues:
            return
        payload = await asyncio.to_thread(build_cluster_snapshot)
        if self._sse_queues:
            self._push_sse(json.dumps(payload, ensure_ascii=False))
        dead: List[WebSocket] = []
        subscribed_ids: Set[int] = set()

        for ws, meta in list(self._connections.items()):
            try:
                await ws.send_json(payload)
                if meta.get("subscribed_server_id") is not None:
                    subscribed_ids.add(int(meta["subscribed_server_id"]))
            except Exception:
                dead.append(ws)

        for ws in dead:
            self.disconnect(ws)

        # Also push fresh server_detail (history + top processes) to clients inspecting a server
        for sid in subscribed_ids:
            detail = await asyncio.to_thread(build_server_detail_snapshot, sid)
            if not detail:
                continue
            for ws, meta in list(self._connections.items()):
                if meta.get("subscribed_server_id") == sid:
                    try:
                        await ws.send_json(detail)
                    except Exception:
                        self.disconnect(ws)


ws_manager = LiveConnectionManager()
