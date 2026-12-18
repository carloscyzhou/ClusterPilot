from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CLUSTERPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLUSTERPILOT_DISABLE_BG_LOOPS", "1")
    monkeypatch.setenv("CLUSTERPILOT_MCP_API_KEY", "")

    import app.config as cfg
    import app.crypto as crypto
    import app.database as db

    cfg.DATA_DIR = tmp_path / "data"
    cfg.UPLOAD_DIR = cfg.DATA_DIR / "uploads"
    cfg.DB_PATH = cfg.DATA_DIR / "clusterpilot.db"
    cfg.SECRET_KEY_PATH = cfg.DATA_DIR / ".secret.key"
    crypto._fernet = None
    db.DB_PATH = cfg.DB_PATH

    from app.main import app

    with TestClient(app) as tc:
        yield tc


PREFIX = "/clusterpliot"


def _login_headers(client: TestClient, username: str = "admin", password: str = "admin123") -> dict:
    r = client.post(f"{PREFIX}/api/auth/login", json={"username": username, "password": password})
    assert r.status_code == 200
    token = r.json()["token"]
    return {"Authorization": f"Bearer {token}"}


def test_health_frontend_and_auth_guard(client: TestClient):
    assert client.get(f"{PREFIX}/api/health").status_code == 200
    assert "ClusterPilot" in client.get(f"{PREFIX}/").text
    assert client.get(f"{PREFIX}/static/app.js").status_code == 200

    # Protected routes require login
    assert client.get(f"{PREFIX}/api/servers").status_code == 401
    assert client.post(f"{PREFIX}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 401

    # Default admin login works
    headers = _login_headers(client)
    assert client.get(f"{PREFIX}/api/auth/me", headers=headers).json()["role"] == "admin"


def test_multi_user_shared_resources_and_audit_logs(client: TestClient):
    admin_h = _login_headers(client)

    # Public self-registration is disabled
    r_reg = client.post(
        f"{PREFIX}/api/auth/register",
        json={"username": "alice", "password": "alice-pass", "display_name": "Alice"},
    )
    assert r_reg.status_code == 403

    # Admin creates member Alice (capital A)
    r_create = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "Alice", "password": "alice-pass", "display_name": "Alice", "role": "member"},
    )
    assert r_create.status_code == 200

    # Login is case-insensitive ('alice' logs into 'Alice')
    alice_h = _login_headers(client, "alice", "alice-pass")

    # Admin adds a server
    s = client.post(
        f"{PREFIX}/api/servers",
        headers=admin_h,
        json={"name": "shared-node", "host": "10.0.0.10", "username": "root", "password": "pw"},
    ).json()

    # Before resource group assignment, Alice cannot see admin's private server
    servers_for_alice = client.get(f"{PREFIX}/api/servers", headers=alice_h).json()
    assert len(servers_for_alice) == 0

    # Admin assigns Alice and the server to a resource group
    alice_id = r_create.json()["id"]
    rg = client.post(
        f"{PREFIX}/api/resource-groups",
        headers=admin_h,
        json={"name": "lab-group", "member_ids": [alice_id], "server_ids": [s["id"]], "colab_account_ids": []},
    )
    assert rg.status_code == 200

    # Now Alice can see the shared server and create a task on it
    servers_for_alice = client.get(f"{PREFIX}/api/servers", headers=alice_h).json()
    assert len(servers_for_alice) == 1
    assert servers_for_alice[0]["id"] == s["id"]

    t = client.post(
        f"{PREFIX}/api/tasks",
        headers=alice_h,
        json={"name": "alice-exp", "command": "python3 run.py", "auto_start": False},
    ).json()
    assert t["created_by_username"] == "Alice"

    # Non-admin cannot access admin user management
    assert client.get(f"{PREFIX}/api/users", headers=alice_h).status_code == 403
    assert len(client.get(f"{PREFIX}/api/users", headers=admin_h).json()) == 2

    # Audit logs show both admin and Alice actions
    logs = client.get(f"{PREFIX}/api/audit-logs", headers=admin_h).json()
    actions_by_user = {(l["username"], l["action"], l["source"]) for l in logs}
    assert ("admin", "server.create", "web") in actions_by_user
    assert ("Alice", "task.create", "web") in actions_by_user

    # WebSocket live connection pushes initial state snapshot
    token = alice_h["Authorization"].split(" ", 1)[1]
    with client.websocket_connect(f"{PREFIX}/ws/live?token={token}") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "state"
        assert msg["summary"]["servers_total"] == 1


def test_deadline_aware_scheduling_and_expiration(client: TestClient):
    import app.database as db
    from app.occupancy import reconcile_server_occupancy
    from app.scheduler import select_server_for_task

    h = _login_headers(client)
    now = time.time()

    s_short = client.post(
        f"{PREFIX}/api/servers",
        headers=h,
        json={
            "name": "node-30m",
            "host": "10.0.0.1",
            "username": "root",
            "password": "pw",
            "release_at": now + 30 * 60,
            "release_buffer_minutes": 10,
        },
    ).json()

    s_med = client.post(
        f"{PREFIX}/api/servers",
        headers=h,
        json={
            "name": "node-3h",
            "host": "10.0.0.2",
            "username": "root",
            "password": "pw",
            "release_at": now + 180 * 60,
            "release_buffer_minutes": 10,
        },
    ).json()

    s_unlim = client.post(
        f"{PREFIX}/api/servers",
        headers=h,
        json={
            "name": "node-unlimited",
            "host": "10.0.0.3",
            "username": "root",
            "password": "pw",
        },
    ).json()

    s_exp = client.post(
        f"{PREFIX}/api/servers",
        headers=h,
        json={
            "name": "node-expired",
            "host": "10.0.0.4",
            "username": "root",
            "password": "pw",
            "release_at": now - 60,
        },
    ).json()

    gpu_metrics = {
        "cpu_percent": 10.0,
        "mem_percent": 20.0,
        "gpus": [{"index": 0, "name": "A100", "util_percent": 0, "mem_used_mb": 0, "mem_total_mb": 40960, "mem_free_mb": 40960}],
    }
    for srv in (s_short, s_med, s_unlim, s_exp):
        db.update_server(srv["id"], {"status": "online", "last_metrics": gpu_metrics, "idle_since": now - 600})

    t_60 = client.post(
        f"{PREFIX}/api/tasks",
        headers=h,
        json={"name": "job-60m", "command": "python3 train.py", "estimated_duration_minutes": 60, "auto_start": True},
    ).json()
    picked_60 = select_server_for_task(t_60)
    assert picked_60 is not None
    assert picked_60[0]["id"] == s_med["id"]

    t_300 = client.post(
        f"{PREFIX}/api/tasks",
        headers=h,
        json={"name": "job-5h", "command": "python3 train.py", "estimated_duration_minutes": 300, "auto_start": True},
    ).json()
    picked_300 = select_server_for_task(t_300)
    assert picked_300 is not None
    assert picked_300[0]["id"] == s_unlim["id"]

    r_bad = client.post(
        f"{PREFIX}/api/tasks",
        headers=h,
        json={
            "name": "manual-too-long",
            "command": "python3 train.py",
            "assign_mode": "manual",
            "server_id": s_short["id"],
            "estimated_duration_minutes": 60,
        },
    )
    assert r_bad.status_code == 400

    fresh_exp = db.get_server(s_exp["id"], include_password=True)
    with patch("app.occupancy.start_occupier") as mock_start:
        reconcile_server_occupancy(fresh_exp)
        mock_start.assert_not_called()

    # 5. Server whose GPU already meets occupancy target (82% >= 30%) stays in 'monitoring' and does NOT occupy
    db.update_server(
        s_unlim["id"],
        {
            "last_metrics": {
                "cpu_percent": 15.0,
                "mem_percent": 20.0,
                "gpus": [{"index": 0, "name": "A800", "util_percent": 82, "mem_used_mb": 427, "mem_total_mb": 81920, "mem_free_mb": 81493}],
            }
        },
    )
    fresh_busy_gpu = db.get_server(s_unlim["id"], include_password=True)
    with patch("app.occupancy.probe_remote_occupier", return_value={"alive": False, "pid": None, "mode": ""}), patch(
        "app.occupancy.start_occupier"
    ) as mock_start:
        reconcile_server_occupancy(fresh_busy_gpu)
        mock_start.assert_not_called()
    assert db.get_server(s_unlim["id"])["occupancy_status"] == "monitoring"

    # 6. After SSH disconnect/reconnect (DB occupancy_pid=None), reconcile re-adopts an already-running remote occupier
    db.update_server(s_unlim["id"], {"occupancy_pid": None, "occupancy_status": "stopped"})
    fresh_reconnect = db.get_server(s_unlim["id"], include_password=True)
    with patch("app.occupancy.probe_remote_occupier", return_value={"alive": True, "pid": 9988, "mode": "occupying"}), patch(
        "app.occupancy.start_occupier"
    ) as mock_start:
        reconcile_server_occupancy(fresh_reconnect)
        mock_start.assert_not_called()
    readopted = db.get_server(s_unlim["id"])
    assert readopted["occupancy_pid"] == 9988
    assert readopted["occupancy_status"] == "running"


def test_personal_mcp_key_and_audit_attribution(client: TestClient):
    admin_h = _login_headers(client)
    r_create = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "bob", "password": "bob-password", "display_name": "Bob", "role": "member"},
    )
    assert r_create.status_code == 200
    bob_h = _login_headers(client, "bob", "bob-password")

    r_key = client.post(f"{PREFIX}/api/mcp-keys", headers=bob_h, json={"name": "bob-cursor"})
    assert r_key.status_code == 200
    raw_mcp_key = r_key.json()["key"]
    key_id = r_key.json()["id"]
    assert raw_mcp_key.startswith("cp_mcp_")

    mcp_h = {"Authorization": f"Bearer {raw_mcp_key}"}

    r_init = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
    )
    assert r_init.status_code == 200
    assert r_init.json()["result"]["serverInfo"]["name"] == "clusterpilot-mcp"

    r_call = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "create_task",
                "arguments": {
                    "name": "bob-mcp-task",
                    "command": "python3 train.py",
                    "estimated_duration_minutes": 45,
                    "auto_start": False,
                },
            },
        },
    )
    assert r_call.status_code == 200
    payload = json.loads(r_call.json()["result"]["content"][0]["text"])
    assert payload["task"]["created_by_username"] == "bob"

    logs = client.get(f"{PREFIX}/api/audit-logs?username=bob&source=mcp", headers=bob_h).json()
    assert len(logs) >= 1
    assert logs[0]["action"] == "task.create"
    assert logs[0]["mcp_key_name"] == "bob-cursor"

    assert client.delete(f"{PREFIX}/api/mcp-keys/{key_id}", headers=bob_h).status_code == 200
    r_revoked = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
    )
    assert r_revoked.status_code == 401


def test_mcp_key_update_name_and_expiry(client: TestClient):
    admin_h = _login_headers(client)
    assert client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "alice", "password": "alice-password", "display_name": "Alice", "role": "member"},
    ).status_code == 200
    assert client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "charlie", "password": "charlie-password", "display_name": "Charlie", "role": "member"},
    ).status_code == 200

    alice_h = _login_headers(client, "alice", "alice-password")
    charlie_h = _login_headers(client, "charlie", "charlie-password")

    r_create = client.post(f"{PREFIX}/api/mcp-keys", headers=alice_h, json={"name": "alice-old"})
    assert r_create.status_code == 200
    created = r_create.json()
    key_id = created["id"]
    raw_key = created["key"]
    assert created["expires_at"] is None

    # Another non-admin user cannot edit Alice's key
    r_forbid = client.post(
        f"{PREFIX}/api/mcp-keys/{key_id}/update",
        headers=charlie_h,
        json={"name": "hijacked"},
    )
    assert r_forbid.status_code == 404

    # Rename and set expiry by days
    r_upd = client.patch(
        f"{PREFIX}/api/mcp-keys/{key_id}",
        headers=alice_h,
        json={"name": "alice-macbook", "expires_in_days": 30},
    )
    assert r_upd.status_code == 200
    body = r_upd.json()
    assert body["name"] == "alice-macbook"
    assert body["expires_at"] is not None
    assert body["expires_at"] > time.time() + 29 * 86400

    # Set expiry into the past -> MCP key should be rejected with 401
    past_ts = time.time() - 60
    r_exp = client.post(
        f"{PREFIX}/api/mcp-keys/{key_id}/update",
        headers=alice_h,
        json={"expires_at": past_ts},
    )
    assert r_exp.status_code == 200
    assert r_exp.json()["name"] == "alice-macbook"
    mcp_h = {"Authorization": f"Bearer {raw_key}"}
    r_expired_call = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert r_expired_call.status_code == 401

    # Clear expiry (back to permanent) -> MCP key works again
    r_perm = client.post(
        f"{PREFIX}/api/mcp-keys/{key_id}/update",
        headers=alice_h,
        json={"clear_expiry": True},
    )
    assert r_perm.status_code == 200
    assert r_perm.json()["expires_at"] is None
    r_ok_call = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    )
    assert r_ok_call.status_code == 200


def test_mcp_stdio_roundtrip(tmp_path: Path):
    env = dict(os.environ)
    env["CLUSTERPILOT_DATA_DIR"] = str(tmp_path / "stdio_data")
    req = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/list", "params": {}}) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "app.mcp_stdio"],
        input=req,
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.strip().splitlines()[0])
    assert resp["id"] == 10
    tool_names = {t["name"] for t in resp["result"]["tools"]}
    assert "list_audit_logs" in tool_names


def test_occupy_worker_clean_shutdown():
    script = Path(__file__).resolve().parent.parent / "app" / "scripts" / "occupy_worker.py"
    proc = subprocess.Popen(
        [
            sys.executable,
            str(script),
            "--gpu-enabled", "0",
            "--cpu-enabled", "1",
            "--cpu-cores", "1",
            "--cpu-util", "15",
            "--memory-mb", "8",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    time.sleep(0.8)
    assert proc.poll() is None
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=5)
    assert proc.returncode == 0
    assert "Exited cleanly" in out


def test_smart_scheduler_bin_packing_best_fit_and_backfill(client: TestClient):
    from app import database as db
    from app import scheduler
    now = time.time()

    # 1. Server A: 1x 24GB GPU (even with legacy max_concurrent_tasks=1)
    srv_1g = db.create_server({
        "name": "node-1gpu-24g",
        "host": "10.0.0.1",
        "port": 22,
        "username": "root",
        "password": "pw",
        "max_concurrent_tasks": 1,
    })
    db.update_server(srv_1g["id"], {
        "status": "online",
        "last_metrics": {
            "cpu_cores": 16,
            "cpu_percent": 10.0,
            "mem_percent": 20.0,
            "gpus": [{"index": 0, "name": "RTX 4090", "util_percent": 0, "mem_free_mb": 24000, "mem_total_mb": 24576}],
        },
    })

    # 2. Server B: 4x 80GB GPUs (even with legacy max_concurrent_tasks=1, system ignores artificial cap)
    srv_4g = db.create_server({
        "name": "node-4gpu-80g",
        "host": "10.0.0.2",
        "port": 22,
        "username": "root",
        "password": "pw",
        "max_concurrent_tasks": 1,
    })
    db.update_server(srv_4g["id"], {
        "status": "online",
        "last_metrics": {
            "cpu_cores": 64,
            "cpu_percent": 10.0,
            "mem_percent": 20.0,
            "gpus": [
                {"index": i, "name": "A800-80GB", "util_percent": 0, "mem_free_mb": 80000, "mem_total_mb": 81920}
                for i in range(4)
            ],
        },
    })

    # Test A: GPU Bin-Packing + Best-Fit VRAM -> 1-GPU 10GB job must pick 1x24GB node, NOT crack open 4x80GB node
    t_small = db.create_task({
        "name": "small-1g-10g",
        "command": "python3 train.py",
        "assign_mode": "auto",
        "gpu_count": 1,
        "min_gpu_mem_mb": 10000,
        "estimated_duration_minutes": 30,
        "auto_start": False,
    })
    picked = scheduler.select_server_for_task(t_small, now=now)
    assert picked is not None
    assert picked[0]["id"] == srv_1g["id"]
    assert picked[1] == [0]

    # Test B: No artificial max_concurrent_tasks cap -> occupy GPU 0,1 on 4-GPU node (2 active tasks already > legacy cap=1)
    running_2g = db.create_task({
        "name": "running-2g",
        "command": "python3 big.py",
        "assign_mode": "manual",
        "server_id": srv_4g["id"],
        "gpu_count": 2,
        "estimated_duration_minutes": 60,
        "auto_start": False,
    })
    db.update_task(running_2g["id"], {
        "status": "running",
        "assigned_server_id": srv_4g["id"],
        "allocated_gpus": "0,1",
        "started_at": now,
    })
    # Also occupy srv_1g so only srv_4g has free GPUs (2 and 3)
    running_1g = db.create_task({
        "name": "running-1g-on-small",
        "command": "python3 s.py",
        "assign_mode": "manual",
        "server_id": srv_1g["id"],
        "gpu_count": 1,
        "estimated_duration_minutes": 90,
        "auto_start": False,
    })
    db.update_task(running_1g["id"], {
        "status": "running",
        "assigned_server_id": srv_1g["id"],
        "allocated_gpus": "0",
        "started_at": now,
    })

    # A 1-GPU task can still land on srv_4g GPU 2 even though legacy max_concurrent_tasks=1
    picked_on_4g = scheduler.select_server_for_task(t_small, now=now)
    assert picked_on_4g is not None
    assert picked_on_4g[0]["id"] == srv_4g["id"]
    assert picked_on_4g[1] == [2]

    # Test C: EASY Backfilling
    # Head task needs 4 GPUs (priority 9) -> blocked until running_2g finishes at now+60m
    head_4g = db.create_task({
        "name": "head-4gpu-job",
        "command": "python3 llm.py",
        "assign_mode": "auto",
        "gpu_count": 4,
        "priority": 9,
        "estimated_duration_minutes": 120,
        "auto_start": True,
    })
    # Short job (20m <= 60m shadow start) SHOULD backfill onto srv_4g
    short_backfill = db.create_task({
        "name": "short-backfill-20m",
        "command": "python3 quick.py",
        "assign_mode": "auto",
        "gpu_count": 1,
        "priority": 5,
        "estimated_duration_minutes": 20,
        "auto_start": True,
    })
    # Long job (120m > 60m shadow start) MUST NOT steal reserved GPUs from head_4g
    long_blocked = db.create_task({
        "name": "long-120m-job",
        "command": "python3 slow.py",
        "assign_mode": "auto",
        "gpu_count": 1,
        "priority": 6,
        "estimated_duration_minutes": 120,
        "auto_start": True,
    })

    launched_names = []

    def _fake_launch(task, server, gpu_ids):
        launched_names.append(task["name"])
        db.update_task(task["id"], {
            "status": "running",
            "assigned_server_id": server["id"],
            "allocated_gpus": ",".join(str(i) for i in gpu_ids),
            "started_at": now,
        })
        return True, "ok"

    orig_launch = scheduler.launch_task
    scheduler.launch_task = _fake_launch
    try:
        cnt = scheduler.dispatch_queued_tasks()
    finally:
        scheduler.launch_task = orig_launch

    assert cnt == 1
    assert launched_names == ["short-backfill-20m"]
    assert db.get_task(head_4g["id"])["status"] == "queued"
    assert db.get_task(long_blocked["id"])["status"] == "queued"
    assert db.get_task(short_backfill["id"])["status"] == "running"


def test_diagnostics_command_inference_and_admin_self_guard(client: TestClient):
    from app import database as db
    from app import scheduler

    h = _login_headers(client, "admin", "admin123")
    me = client.get(f"{PREFIX}/api/auth/me", headers=h).json()

    # 1. Admin cannot disable or demote self
    assert client.put(f"{PREFIX}/api/users/{me['id']}", headers=h, json={"is_active": False}).status_code == 400
    assert client.put(f"{PREFIX}/api/users/{me['id']}", headers=h, json={"role": "member"}).status_code == 400

    # 2. Command heuristic auto-detects multi-GPU flags
    assert scheduler.infer_command_gpu_count("torchrun --nproc_per_node=4 train.py") == 4
    assert scheduler.infer_command_gpu_count("deepspeed --num_gpus 2 run.py") == 2
    assert scheduler.infer_command_gpu_count("CUDA_VISIBLE_DEVICES=0,1,2 python3 train.py") == 3

    # 3. Unsatisfiable task gets explicit diagnostic message in error_message & warnings
    srv = db.create_server({
        "name": "single-80g",
        "host": "10.0.0.9",
        "port": 22,
        "username": "root",
        "password": "pw",
        "release_at": time.time() + 3600,  # 60 min
        "release_buffer_minutes": 10,
    })
    db.update_server(srv["id"], {
        "status": "online",
        "last_metrics": {
            "cpu_cores": 32,
            "cpu_percent": 5.0,
            "mem_percent": 10.0,
            "disk_percent": 95.0,
            "gpus": [{"index": 0, "name": "A800-80GB", "util_percent": 0, "mem_free_mb": 80000, "mem_total_mb": 81920}],
        },
    })

    r = client.post(
        f"{PREFIX}/api/tasks",
        headers=h,
        json={
            "name": "impossible-4gpu",
            "command": "torchrun --nproc_per_node=4 train.py",
            "min_gpu_mem_mb": 90000,
            "estimated_duration_minutes": 120,
            "auto_start": True,
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["gpu_count"] == 4
    assert "不可满足" in body["error_message"]
    assert any("4" in w for w in body.get("warnings", []))

    # 4. Summary reports disk_warning_servers when disk >= 90%
    summary = client.get(f"{PREFIX}/api/summary", headers=h).json()
    assert len(summary["disk_warning_servers"]) == 1
    assert summary["disk_warning_servers"][0]["name"] == "single-80g"

    # 5. start_occupier works cleanly when env_status == 'ready' (no UnboundLocalError on resolved_py)
    from app import occupancy
    db.update_server(srv["id"], {"env_status": "ready"})
    fresh_srv = db.get_server(srv["id"], include_password=True)
    with patch.object(occupancy, "deploy_occupier", return_value=(True, "ok")), \
         patch.object(occupancy, "stop_occupier", return_value=(True, "ok")), \
         patch.object(occupancy, "push_occupier_config", return_value=(True, "ok")), \
         patch.object(occupancy, "_remote_occupier_dir", return_value="/tmp/_occ"), \
         patch.object(occupancy.ssh_manager, "exec_command", return_value=(0, "12345\n", "")):
        ok, msg = occupancy.start_occupier(fresh_srv)
        assert ok, msg
        assert "12345" in msg

    # 6. R2-04: invalid / out-of-range gpu_indices gets explicit queue_reason diagnostic
    r_bad_idx = client.post(
        f"{PREFIX}/api/tasks",
        headers=h,
        json={
            "name": "bad-gpu-idx",
            "command": "python3 train.py",
            "gpu_count": 1,
            "gpu_indices": "1",
            "auto_start": True,
        },
    )
    assert r_bad_idx.status_code == 200
    b_idx = r_bad_idx.json()
    assert "不可满足" in b_idx["error_message"]
    assert "[1]" in b_idx["error_message"]

    # 7. R2-05b: MCP create_task validates server_id existence & manual mode requirement cleanly
    from app.mcp_server import _execute_tool
    res_missing = _execute_tool("create_task", {"name": "t", "command": "echo 1", "assign_mode": "manual", "server_id": 999})
    assert res_missing["ok"] is False
    assert "999" in res_missing["error"]
    res_empty = _execute_tool("create_task", {"name": "t", "command": "echo 1", "assign_mode": "manual"})
    assert res_empty["ok"] is False
    assert "server_id" in res_empty["error"]


def test_mcp_annotations_error_unification_and_bugfixes(client: TestClient):
    admin_h = _login_headers(client)
    r_key = client.post(f"{PREFIX}/api/mcp-keys", headers=admin_h, json={"name": "qa-mcp"})
    assert r_key.status_code == 200
    mcp_h = {"Authorization": f"Bearer {r_key.json()['key']}"}

    def mcp_call(tool_name: str, arguments: dict, req_id: int = 1):
        resp = client.post(
            f"{PREFIX}/mcp",
            headers=mcp_h,
            json={"jsonrpc": "2.0", "id": req_id, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments}},
        )
        assert resp.status_code == 200
        body = resp.json()["result"]
        return json.loads(body["content"][0]["text"]), body.get("isError", False)

    # 1. Verify all tools carry MCP ToolAnnotations (read-only / edit / destructive)
    r_list = client.post(
        f"{PREFIX}/mcp",
        headers=mcp_h,
        json={"jsonrpc": "2.0", "id": 100, "method": "tools/list", "params": {}},
    )
    assert r_list.status_code == 200
    tools = r_list.json()["result"]["tools"]
    assert len(tools) == 34
    by_name = {t["name"]: t for t in tools}
    for t in tools:
        ann = t.get("annotations")
        assert isinstance(ann, dict), f"Missing annotations for {t['name']}"
        for k in ("title", "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert k in ann, f"Missing annotation {k} on {t['name']}"
    assert by_name["list_servers"]["annotations"]["readOnlyHint"] is True
    assert by_name["run_remote_command"]["annotations"]["readOnlyHint"] is True
    assert by_name["update_server"]["annotations"]["readOnlyHint"] is False
    assert by_name["update_server"]["annotations"]["destructiveHint"] is False
    assert by_name["delete_task"]["annotations"]["destructiveHint"] is True
    assert by_name["stop_colab_server"]["annotations"]["destructiveHint"] is True

    # 2. First call injects _mcp_update_notice with v2.10.0; second call does not
    d1, err1 = mcp_call("list_proxies", {}, req_id=101)
    assert not err1
    assert "_mcp_update_notice" in d1
    assert "v2.10.0" in d1["_mcp_update_notice"]
    d2, err2 = mcp_call("list_proxies", {}, req_id=102)
    assert not err2
    assert "_mcp_update_notice" not in d2

    # 3. BUG-2: scalar expiry_reminder_hours=2 works & normalizes to [2.0]
    d_add, _ = mcp_call(
        "add_server",
        {"name": "scalar-rem-srv", "host": "10.0.0.99", "username": "root", "password": "pw", "expiry_reminder_hours": 2},
        req_id=103,
    )
    assert d_add["ok"] is True
    sid = d_add["server"]["id"]
    assert d_add["server"]["expiry_reminder_hours"] == [2.0]

    # 4. BUG-1: non-existent proxy_id in add_server / update_server and server_id in update_task return clean JSON
    d_bad_add, _ = mcp_call(
        "add_server",
        {"name": "bad-proxy-srv", "host": "10.0.0.98", "username": "root", "password": "pw", "proxy_id": 99999},
        req_id=104,
    )
    assert d_bad_add["ok"] is False
    assert "99999" in d_bad_add["error"]

    d_bad_upd, _ = mcp_call("update_server", {"server_id": sid, "proxy_id": 99999}, req_id=105)
    assert d_bad_upd["ok"] is False
    assert "99999" in d_bad_upd["error"]

    d_task, _ = mcp_call("create_task", {"name": "upd-test", "command": "echo hi", "auto_start": False}, req_id=106)
    tid = d_task["task"]["id"]
    d_bad_tupd, _ = mcp_call("update_task", {"task_id": tid, "server_id": 99999}, req_id=107)
    assert d_bad_tupd["ok"] is False
    assert "99999" in d_bad_tupd["error"]

    # 5. BUG-2: configure_occupancy out-of-range returns clean Chinese JSON error (not raw Pydantic traceback)
    d_occ_err, is_err = mcp_call("configure_occupancy", {"gpu_memory_ratio": 2.0}, req_id=108)
    assert is_err is True
    assert d_occ_err["ok"] is False
    assert "参数校验失败" in d_occ_err["error"]
    assert "gpu_memory_ratio" in d_occ_err["error"]

    # 6. BUG-3: non-existent server_id in get_server_status / control_occupancy / get_server_history returns JSON
    for tool_name, tool_args in (
        ("get_server_status", {"server_id": 99999}),
        ("control_occupancy", {"server_id": 99999, "action": "logs"}),
        ("get_server_history", {"server_id": 99999}),
    ):
        d_nf, _ = mcp_call(tool_name, tool_args, req_id=109)
        assert d_nf["ok"] is False
        assert "99999" in d_nf["error"]

    # 7. Dynamic Colab accelerator parsing, caching & relaxed MCP schema
    from app.colab_manager import parse_eligible_accelerators
    from app import database as db

    gpus, tpus = parse_eligible_accelerators({
        "eligibleGpus": ["T4", "B200", "L4"],
        "eligibleAccelerators": [
            {"variant": "VARIANT_GPU", "models": ["H100", "B200"]},
            {"variant": "VARIANT_TPU", "models": ["V5E1", "V7E1"]},
        ],
    })
    assert gpus[0] == "B200"
    assert "H100" in gpus and "L4" in gpus and "T4" in gpus
    assert tpus == ["V7E1", "V5E1"]

    # create_task colab_accelerator schema no longer has rigid enum
    assert "enum" not in by_name["create_task"]["inputSchema"]["properties"]["colab_accelerator"]

    acc = db.upsert_colab_account({"email": "colab-dyn@example.com", "display_name": "Dyn"})
    db.update_colab_account(acc["id"], {"eligible_gpus": gpus, "eligible_tpus": tpus, "current_balance": 120.0})
    d_colab, _ = mcp_call("list_colab_accounts", {}, req_id=110)
    assert d_colab["available_gpus"][0] == "B200"
    assert "V7E1" in d_colab["available_tpus"]
    assert d_colab["accounts"][0]["eligible_gpus"][0] == "B200"

    # 8. Server file upload (Web API + MCP upload_remote_file)
    from app.ssh_manager import ssh_manager as _sshm
    uploaded_records = []
    orig_resolve = _sshm.resolve_remote_path
    orig_ensure = _sshm.ensure_remote_dir
    orig_upload = _sshm.upload_file
    try:
        _sshm.resolve_remote_path = lambda srv, p: p.replace("~", "/root")
        _sshm.ensure_remote_dir = lambda srv, d: None
        def _fake_upload(srv, local_path, remote_path, normalize_lf=None):
            with open(local_path, "rb") as f:
                uploaded_records.append((remote_path, f.read()))
            return remote_path
        _sshm.upload_file = _fake_upload

        r_up = client.post(
            f"{PREFIX}/api/servers/{sid}/upload",
            headers=admin_h,
            data={"remote_dir": "~/datasets"},
            files=[("files", ("sample.txt", b"hello-upload", "text/plain"))],
        )
        assert r_up.status_code == 200
        up_body = r_up.json()
        assert up_body["ok"] is True
        assert up_body["remote_dir"] == "/root/datasets"
        assert up_body["files"][0]["remote_path"] == "/root/datasets/sample.txt"
        assert uploaded_records[-1] == ("/root/datasets/sample.txt", b"hello-upload")

        d_mcp_up, err_up = mcp_call(
            "upload_remote_file",
            {"server_id": sid, "remote_path": "~/datasets/from_mcp.txt", "content": "mcp-data"},
            req_id=111,
        )
        assert not err_up
        assert d_mcp_up["ok"] is True
        assert d_mcp_up["remote_path"] == "/root/datasets/from_mcp.txt"
        assert uploaded_records[-1] == ("/root/datasets/from_mcp.txt", b"mcp-data")
    finally:
        _sshm.resolve_remote_path = orig_resolve
        _sshm.ensure_remote_dir = orig_ensure
        _sshm.upload_file = orig_upload


def test_colab_idle_auto_stop_and_orphan_release(client, monkeypatch):
    """Regression test:
    1) Colab server with idle_since=None (cleared by launch_task) must persist idle_since on first idle poll
       and auto-stop/delete once colab_auto_stop_minutes elapses.
    2) Offline Colab server (collect_metrics exception) still enforces idle auto-stop.
    3) Deleting a queued Colab task mid-provisioning immediately releases the freshly provisioned server.
    """
    from app import database as db
    from app import scheduler
    from app import colab_manager

    unassigned = []
    monkeypatch.setattr(colab_manager, "unassign_colab_runtime", lambda acc, ep, persist_cb=None: unassigned.append(ep))
    monkeypatch.setattr(scheduler, "_sync_colab_account_ccu", lambda acc: None)
    monkeypatch.setattr(scheduler.ssh_manager, "close_server", lambda sid: None)

    acc = db.upsert_colab_account({"email": "colab-autostop@example.com", "display_name": "AutoStop"})
    db.update_colab_account(acc["id"], {"current_balance": 100.0})

    # 1. Idle Colab server with idle_since=None
    srv = db.create_server({
        "name": "colab-t4-idle-test",
        "host": "colab-runtime",
        "port": 22,
        "username": "root",
        "auth_type": "key",
        "provider": "colab",
        "colab_account_id": acc["id"],
        "colab_endpoint": "ep-idle-01",
        "colab_accelerator": "T4",
        "colab_auto_stop_minutes": 1,
    })
    sid = srv["id"]
    db.update_server(sid, {"idle_since": None})

    t0 = 1_800_000_000.0
    # First idle check: persists idle_since=t0, does not stop yet
    assert scheduler._reconcile_colab_auto_stop(db.get_server(sid, include_password=True), t0) is False
    fresh = db.get_server(sid, include_password=True)
    assert fresh is not None
    assert fresh["idle_since"] == t0
    assert unassigned == []

    # 30s later: still below 1 minute
    assert scheduler._reconcile_colab_auto_stop(fresh, t0 + 30.0) is False
    assert db.get_server(sid) is not None

    # 65s later: exceeds 1 minute -> unassigns and deletes server
    assert scheduler._reconcile_colab_auto_stop(fresh, t0 + 65.0) is True
    assert unassigned == ["ep-idle-01"]
    assert db.get_server(sid) is None

    # 2. Offline Colab server (collect_metrics raises) still auto-stops once idle_since exceeded
    srv2 = db.create_server({
        "name": "colab-t4-offline-test",
        "host": "colab-runtime",
        "port": 22,
        "username": "root",
        "auth_type": "key",
        "provider": "colab",
        "colab_account_id": acc["id"],
        "colab_endpoint": "ep-offline-02",
        "colab_accelerator": "T4",
        "colab_auto_stop_minutes": 1,
    })
    sid2 = srv2["id"]
    db.update_server(sid2, {"idle_since": time.time() - 120.0})
    monkeypatch.setattr(scheduler.ssh_manager, "probe_system_metrics", lambda s: (_ for _ in ()).throw(RuntimeError("tunnel dropped")))
    scheduler.poll_server(db.get_server(sid2, include_password=True))
    assert "ep-offline-02" in unassigned
    assert db.get_server(sid2) is None

    # 3. Provisioning race: task deleted while _provision_or_reuse_colab_server is running -> orphan auto-released
    task = db.create_task({
        "name": "colab-race-task",
        "command": "echo hi",
        "assign_mode": "colab",
        "colab_account_id": acc["id"],
        "colab_accelerator": "T4",
        "colab_auto_stop_minutes": 1,
        "status": "queued",
    })
    tid = task["id"]

    def _fake_provision(t):
        # Simulate user deleting task while Colab provisioning was in flight
        db.delete_task(int(t["id"]))
        s = db.create_server({
            "name": "colab-t4-race-orphan",
            "host": "colab-runtime",
            "port": 22,
            "username": "root",
            "auth_type": "key",
            "provider": "colab",
            "colab_account_id": acc["id"],
            "colab_endpoint": "ep-race-03",
            "colab_accelerator": "T4",
            "colab_auto_stop_minutes": 1,
        })
        full = db.get_server(s["id"], include_password=True)
        full["_freshly_provisioned"] = True
        return full, ""

    monkeypatch.setattr(scheduler, "_provision_or_reuse_colab_server", _fake_provision)
    dispatched = scheduler.dispatch_queued_tasks()
    assert dispatched == 0
    assert "ep-race-03" in unassigned
    assert all(s["name"] != "colab-t4-race-orphan" for s in db.list_servers())


def test_diagnose_unschedulable_ignores_colab_and_colab_cu_fallback(client, monkeypatch):
    """Regression test:
    1) An online Colab server (release_at=None) must NOT suppress lease-overflow diagnosis
       for auto-mode tasks when SSH servers are online.
    2) A finished Colab task still records non-zero consumed_cu via tier fallback even when
       account.consumption_rate_hourly is 0.0.
    """
    from app import database as db
    from app import scheduler

    now = time.time()
    ssh_srv = db.create_server({
        "name": "ssh-lease-node",
        "host": "10.0.0.50",
        "port": 22,
        "username": "root",
        "password": "pw",
        "release_at": now + 3600,  # 60 min remaining
        "release_buffer_minutes": 10,
    })
    db.update_server(ssh_srv["id"], {
        "status": "online",
        "last_metrics": {
            "gpus": [{"index": 0, "name": "NVIDIA A800-SXM4-80GB", "mem_total_mb": 81920, "mem_free_mb": 81920, "util_percent": 0}]
        },
    })

    acc = db.upsert_colab_account({"email": "colab-diag@example.com", "display_name": "Diag"})
    db.update_colab_account(acc["id"], {"current_balance": 100.0, "consumption_rate_hourly": 0.0, "last_synced_at": now})
    colab_srv = db.create_server({
        "name": "colab-t4-diag",
        "host": "colab-runtime",
        "port": 22,
        "username": "root",
        "auth_type": "key",
        "provider": "colab",
        "colab_account_id": acc["id"],
        "colab_endpoint": "ep-diag-01",
        "colab_accelerator": "T4",
        "colab_auto_stop_minutes": 2,
    })
    db.update_server(colab_srv["id"], {
        "status": "online",
        "last_metrics": {
            "gpus": [{"index": 0, "name": "Tesla T4", "mem_total_mb": 15360, "mem_free_mb": 15360, "util_percent": 0}]
        },
    })

    # 1. Auto task exceeding SSH lease must still get lease-overflow diagnosis despite online Colab server
    diag = scheduler.diagnose_unschedulable_task({
        "assign_mode": "auto",
        "gpu_count": 1,
        "min_gpu_mem_mb": 0,
        "estimated_duration_minutes": 99999,
    }, now=now)
    assert diag is not None
    assert "租期" in diag

    # 2. Colab task completion records non-zero consumed_cu even if consumption_rate_hourly == 0.0
    task = db.create_task({
        "name": "colab-cu-fallback-task",
        "command": "echo ok",
        "assign_mode": "colab",
        "colab_account_id": acc["id"],
        "colab_accelerator": "T4",
        "status": "running",
    })
    db.update_task(task["id"], {
        "status": "running",
        "assigned_server_id": colab_srv["id"],
        "pid": 12345,
        "pgid": 12345,
        "started_at": now - 600.0,  # ran 10 minutes
        "remote_dir": "/content/clusterpilot_tasks/task_cu",
    })
    monkeypatch.setattr(scheduler.ssh_manager, "probe_system_metrics", lambda s: {
        "cpu_percent": 1.0, "mem_percent": 5.0,
        "gpus": [{"index": 0, "name": "Tesla T4", "mem_total_mb": 15360, "mem_used_mb": 0, "mem_free_mb": 15360, "util_percent": 0}],
        "gpu_procs": {},
    })
    monkeypatch.setattr(scheduler.ssh_manager, "probe_process_tree", lambda s, pid, pgid, gpu_procs=None: {"alive": False, "paused": False})
    monkeypatch.setattr(scheduler.ssh_manager, "exec_command", lambda s, cmd, timeout=8: (0, "0\n", ""))
    monkeypatch.setattr(scheduler, "_sync_colab_account_ccu", lambda a: None)

    scheduler.poll_server(db.get_server(colab_srv["id"], include_password=True))
    updated = db.get_task(task["id"])
    assert updated["status"] == "completed"
    assert updated["consumed_cu"] > 0.0



def test_colab_instance_visibility_isolated_per_user(client: TestClient):
    from app import database as db

    admin_h = _login_headers(client)
    u1 = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "u_colab_a", "password": "pass-a", "display_name": "UserA", "role": "member"},
    ).json()
    u2 = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "u_colab_b", "password": "pass-b", "display_name": "UserB", "role": "member"},
    ).json()

    acc = db.upsert_colab_account({"email": "shared-colab@example.com", "display_name": "SharedColab"})
    rg = db.create_resource_group("shared-colab-rg", "shared")
    db.update_resource_group(rg["id"], {"member_ids": [u1["id"], u2["id"]], "colab_ids": [acc["id"]]})

    s_a = db.create_server({
        "name": "colab-t4-user-a",
        "host": "colab-runtime",
        "port": 22,
        "username": "root",
        "auth_type": "key",
        "provider": "colab",
        "colab_account_id": acc["id"],
        "colab_endpoint": "ep-user-a",
        "colab_accelerator": "T4",
        "owner_user_id": u1["id"],
        "owner_username": "u_colab_a",
    })
    s_b = db.create_server({
        "name": "colab-t4-user-b",
        "host": "colab-runtime",
        "port": 22,
        "username": "root",
        "auth_type": "key",
        "provider": "colab",
        "colab_account_id": acc["id"],
        "colab_endpoint": "ep-user-b",
        "colab_accelerator": "T4",
        "owner_user_id": u2["id"],
        "owner_username": "u_colab_b",
    })

    h_a = _login_headers(client, "u_colab_a", "pass-a")
    h_b = _login_headers(client, "u_colab_b", "pass-b")

    names_a = {s["name"] for s in client.get(f"{PREFIX}/api/servers", headers=h_a).json()}
    names_b = {s["name"] for s in client.get(f"{PREFIX}/api/servers", headers=h_b).json()}
    names_admin = {s["name"] for s in client.get(f"{PREFIX}/api/servers", headers=admin_h).json()}

    assert s_a["name"] in names_a and s_b["name"] not in names_a
    assert s_b["name"] in names_b and s_a["name"] not in names_b
    assert s_a["name"] in names_admin and s_b["name"] in names_admin


def test_llm_keys_isolation_proxy_relay_and_mcp(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    import app.llm_gateway as lg

    admin_h = _login_headers(client)
    u1 = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "llm_alice", "password": "pass-alice", "display_name": "Alice", "role": "member"},
    ).json()
    u2 = client.post(
        f"{PREFIX}/api/users",
        headers=admin_h,
        json={"username": "llm_bob", "password": "pass-bob", "display_name": "Bob", "role": "member"},
    ).json()
    h_alice = _login_headers(client, "llm_alice", "pass-alice")
    h_bob = _login_headers(client, "llm_bob", "pass-bob")

    # 1. Preset providers list includes OpenAI, Anthropic, DeepSeek, Custom
    r_prov = client.get(f"{PREFIX}/api/llm/providers", headers=h_alice)
    assert r_prov.status_code == 200
    prov_ids = {p["id"] for p in r_prov.json()["providers"]}
    assert {"openai", "anthropic", "deepseek", "gemini", "custom"}.issubset(prov_ids)

    # 2. Create a shared platform proxy and reuse it in LLM key
    r_px = client.post(
        f"{PREFIX}/api/proxies",
        headers=admin_h,
        json={"name": "llm-socks", "url": "socks5://127.0.0.1:10808", "username": "u", "password": "p"},
    )
    assert r_px.status_code == 200
    proxy_id = r_px.json()["id"]

    # 3. Alice creates two keys for the same provider (OpenAI) + one Anthropic + one custom provider
    r_k1 = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_alice,
        json={"provider": "openai", "name": "OpenAI-主力", "api_key": "sk-real-openai-1111", "proxy_id": proxy_id},
    )
    assert r_k1.status_code == 200
    k1 = r_k1.json()
    assert k1["base_url"] == "https://api.openai.com/v1"
    assert k1["use_proxy"] is True
    assert k1["proxy_name"] == "llm-socks"
    assert k1["relay_token"].startswith("cp_llm_")
    assert "api_key" not in k1
    assert k1["api_key_masked"] == "sk-rea...1111"

    r_k2 = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_alice,
        json={"provider": "openai", "name": "OpenAI-备用", "api_key": "sk-real-openai-2222"},
    )
    assert r_k2.status_code == 200

    r_k3 = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_alice,
        json={"provider": "anthropic", "name": "Claude-主力", "api_key": "sk-ant-real-3333", "proxy_id": proxy_id},
    )
    assert r_k3.status_code == 200
    k3 = r_k3.json()
    assert k3["api_format"] == "anthropic"

    r_k4 = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_alice,
        json={
            "provider": "custom",
            "name": "自建-vLLM",
            "base_url": "https://my-vllm.internal/v1/",
            "api_key": "vllm-secret-4444",
            "default_model": "qwen2.5-72b",
        },
    )
    assert r_k4.status_code == 200
    assert r_k4.json()["base_url"] == "https://my-vllm.internal/v1"

    # 4. Strict per-user isolation: Bob AND Admin cannot see/edit/delete Alice's keys
    assert len(client.get(f"{PREFIX}/api/llm/keys", headers=h_alice).json()) == 4
    assert client.get(f"{PREFIX}/api/llm/keys", headers=h_bob).json() == []
    assert client.get(f"{PREFIX}/api/llm/keys", headers=admin_h).json() == []
    assert client.post(f"{PREFIX}/api/llm/keys/{k1['id']}/update", headers=h_bob, json={"name": "hacked"}).status_code == 404
    assert client.post(f"{PREFIX}/api/llm/keys/{k1['id']}/update", headers=admin_h, json={"name": "hacked"}).status_code == 404
    assert client.post(f"{PREFIX}/api/llm/keys/{k1['id']}/delete", headers=admin_h).status_code == 404

    # Bob can use the exact same key name "OpenAI-主力" without conflict
    r_bob_k = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_bob,
        json={"provider": "openai", "name": "OpenAI-主力", "api_key": "sk-bob-key-9999"},
    )
    assert r_bob_k.status_code == 200

    # 5. Relay gateway forwarding (mock httpx.AsyncClient to capture upstream URL, headers, and proxy)
    captured: list = []

    class _FakeResp:
        def __init__(self, payload: bytes, status_code: int = 200):
            self._payload = payload
            self.status_code = status_code
            self.headers = {"content-type": "application/json"}

        async def aiter_bytes(self):
            yield self._payload

        async def aclose(self):
            return None

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def build_request(self, method, url, headers=None, content=None):
            return {"method": method, "url": url, "headers": dict(headers or {}), "content": content}

        async def send(self, req, stream=False):
            captured.append({"client_kwargs": dict(self.kwargs), "req": req, "stream": stream})
            return _FakeResp(b'{"id":"chatcmpl-ok","choices":[{"message":{"content":"hi"}}]}')

        async def aclose(self):
            return None

    monkeypatch.setattr(lg.httpx, "AsyncClient", _FakeAsyncClient)

    # OpenAI relay via /llm/v1/chat/completions with proxy
    r_relay_oai = client.post(
        f"{PREFIX}/llm/v1/chat/completions",
        headers={"Authorization": f"Bearer {k1['relay_token']}"},
        json={"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_relay_oai.status_code == 200
    assert r_relay_oai.json()["id"] == "chatcmpl-ok"
    assert captured[-1]["req"]["url"] == "https://api.openai.com/v1/chat/completions"
    assert captured[-1]["req"]["headers"]["authorization"] == "Bearer sk-real-openai-1111"
    assert captured[-1]["client_kwargs"]["proxy"] == "socks5://u:p@127.0.0.1:10808"

    # Anthropic relay via /llm/v1/messages using x-api-key
    r_relay_ant = client.post(
        f"{PREFIX}/llm/v1/messages",
        headers={"x-api-key": k3["relay_token"]},
        json={"model": "claude-sonnet-4-20250514", "max_tokens": 32, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_relay_ant.status_code == 200
    assert captured[-1]["req"]["url"] == "https://api.anthropic.com/v1/messages"
    assert captured[-1]["req"]["headers"]["x-api-key"] == "sk-ant-real-3333"
    assert captured[-1]["req"]["headers"]["anthropic-version"] == "2023-06-01"
    assert "authorization" not in {k.lower() for k in captured[-1]["req"]["headers"]}

    # Usage count incremented
    alice_keys = {k["id"]: k for k in client.get(f"{PREFIX}/api/llm/keys", headers=h_alice).json()}
    assert alice_keys[k1["id"]]["request_count"] == 1
    assert alice_keys[k3["id"]]["request_count"] == 1

    # Rotating relay token invalidates old token
    r_rot = client.post(
        f"{PREFIX}/api/llm/keys/{k1['id']}/update",
        headers=h_alice,
        json={"rotate_relay_token": True},
    )
    assert r_rot.status_code == 200
    new_tok = r_rot.json()["relay_token"]
    assert new_tok != k1["relay_token"]
    r_old = client.post(
        f"{PREFIX}/llm/v1/chat/completions",
        headers={"Authorization": f"Bearer {k1['relay_token']}"},
        json={"model": "gpt-4o-mini", "messages": []},
    )
    assert r_old.status_code == 401
    r_new = client.post(
        f"{PREFIX}/llm/v1/chat/completions",
        headers={"Authorization": f"Bearer {new_tok}"},
        json={"model": "gpt-4o-mini", "messages": []},
    )
    assert r_new.status_code == 200

    # Deleting the shared proxy cleanly falls back LLM key to direct
    assert client.post(f"{PREFIX}/api/proxies/{proxy_id}/delete", headers=admin_h).status_code == 200
    alice_keys_after = {k["id"]: k for k in client.get(f"{PREFIX}/api/llm/keys", headers=h_alice).json()}
    assert alice_keys_after[k1["id"]]["proxy_id"] is None
    assert alice_keys_after[k1["id"]]["use_proxy"] is False

    # 6. MCP tools parity & per-user isolation
    mcp_alice_key = client.post(f"{PREFIX}/api/mcp-keys", headers=h_alice, json={"name": "alice-mcp"}).json()["key"]
    mcp_bob_key = client.post(f"{PREFIX}/api/mcp-keys", headers=h_bob, json={"name": "bob-mcp"}).json()["key"]

    def _mcp(key: str, tool: str, args: dict):
        r = client.post(
            f"{PREFIX}/mcp",
            headers={"Authorization": f"Bearer {key}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
        )
        assert r.status_code == 200
        return json.loads(r.json()["result"]["content"][0]["text"])

    mc_prov = _mcp(mcp_alice_key, "list_llm_providers", {})
    assert any(p["id"] == "deepseek" for p in mc_prov["providers"])

    mc_create = _mcp(
        mcp_alice_key,
        "create_llm_key",
        {"provider": "deepseek", "name": "DS-MCP", "api_key": "sk-ds-mcp-5555"},
    )
    assert mc_create["ok"] is True
    ds_id = mc_create["key"]["id"]

    # Bob's MCP cannot see or delete Alice's DS-MCP key
    bob_list = _mcp(mcp_bob_key, "list_llm_keys", {})
    assert all(k["id"] != ds_id for k in bob_list["keys"])
    bob_del = _mcp(mcp_bob_key, "delete_llm_key", {"key_id": ds_id})
    assert bob_del["ok"] is False

    # Alice can delete her own key via MCP
    alice_del = _mcp(mcp_alice_key, "delete_llm_key", {"key_id": ds_id})
    assert alice_del["ok"] is True

    # 7. Dynamic model fetching via base_url + key, caching available_models, and stale/daily auto-refresh
    fetch_calls = []

    class _FakeModelsResp:
        def __init__(self, models_list):
            self.status_code = 200
            self._models = models_list
            self.text = ""

        def json(self):
            return {"data": [{"id": m} for m in self._models]}

    upstream_model_versions = [
        ["gpt-4o", "gpt-4o-mini", "o3-mini"],
        ["gpt-4o", "gpt-4o-mini", "o3-mini", "gpt-5-preview"],
    ]

    class _FakeModelClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            idx = min(len(fetch_calls), len(upstream_model_versions) - 1)
            fetch_calls.append({"url": url, "headers": dict(headers or {}), "kwargs": dict(self.kwargs)})
            return _FakeModelsResp(upstream_model_versions[idx])

    monkeypatch.setattr(lg.httpx, "AsyncClient", _FakeModelClient)

    # Ad-hoc fetch before saving key (from modal)
    r_fetch = client.post(
        f"{PREFIX}/api/llm/models/fetch",
        headers=h_alice,
        json={"base_url": "https://api.openai.com/v1", "api_key": "sk-live-fetch", "api_format": "openai"},
    )
    assert r_fetch.status_code == 200
    assert r_fetch.json()["ok"] is True
    assert r_fetch.json()["models"] == ["gpt-4o", "gpt-4o-mini", "o3-mini"]
    assert fetch_calls[-1]["url"] == "https://api.openai.com/v1/models"

    # Save key with fetched available_models
    r_saved_m = client.post(
        f"{PREFIX}/api/llm/keys",
        headers=h_alice,
        json={
            "provider": "openai",
            "name": "OpenAI-动态模型",
            "api_key": "sk-live-fetch",
            "default_model": "gpt-4o",
            "available_models": r_fetch.json()["models"],
        },
    )
    assert r_saved_m.status_code == 200
    km = r_saved_m.json()
    assert km["available_models"] == ["gpt-4o", "gpt-4o-mini", "o3-mini"]
    assert km["models_synced_at"] is not None

    # refresh=auto while fresh returns cached models without hitting upstream
    prev_calls = len(fetch_calls)
    r_auto_fresh = client.get(f"{PREFIX}/api/llm/keys/{km['id']}/models?refresh=auto", headers=h_alice)
    assert r_auto_fresh.status_code == 200
    assert r_auto_fresh.json()["refreshed"] is False
    assert len(fetch_calls) == prev_calls

    # Backdate models_synced_at to yesterday -> refresh=auto automatically fetches latest upstream models!
    from app import database as db_mod
    with db_mod.db_session() as conn:
        conn.execute("UPDATE llm_keys SET models_synced_at = ? WHERE id = ?", (time.time() - 90000, km["id"]))

    mc_models = _mcp(mcp_alice_key, "list_llm_models", {"key_id": km["id"], "refresh": "auto"})
    assert mc_models["ok"] is True
    assert mc_models["refreshed"] is True
    assert "gpt-5-preview" in mc_models["models"]
    assert len(fetch_calls) == prev_calls + 1

    # Stored list in DB is now updated to latest models
    r_cached = client.get(f"{PREFIX}/api/llm/keys/{km['id']}/models?refresh=false", headers=h_alice)
    assert "gpt-5-preview" in r_cached.json()["models"]



