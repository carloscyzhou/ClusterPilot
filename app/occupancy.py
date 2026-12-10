from __future__ import annotations

import base64
import hashlib
import json
import posixpath
import shlex
import time
from pathlib import Path
from typing import Any, Dict, Tuple

from app import database as db
from app.models import OccupancyConfig
from app.ssh_manager import ssh_manager

OCCUPIER_LOCAL_PATH = Path(__file__).resolve().parent / "scripts" / "occupy_worker.py"
BOOTSTRAP_LOCAL_PATH = Path(__file__).resolve().parent / "scripts" / "bootstrap_worker.sh"


def _local_script_hash() -> str:
    data = OCCUPIER_LOCAL_PATH.read_bytes()
    return hashlib.sha256(data).hexdigest()[:16]


def _remote_occupier_dir(server: Dict[str, Any]) -> str:
    base = ssh_manager.resolve_remote_path(server, server.get("work_dir", "~/clusterpilot_tasks"))
    return posixpath.join(base, "_occupier")


def ensure_worker_environment(server: Dict[str, Any], auto_install: bool = True) -> Tuple[bool, str, str]:
    """
    Upload and execute zero-dependency `bootstrap_worker.sh` on the remote worker.
    Verifies python3, /proc, and libcuda.so.1 (CUDA Driver API for PTX GPU burner) in < 1 second
    with zero PyTorch download required!
    """
    sid = int(server["id"])
    cfg = OccupancyConfig(**server.get("occupancy_config", {}))
    cur_py = cfg.python_path or "python3"
    db.update_server(sid, {"env_status": "checking", "env_message": "正在自检客机运行环境..."})

    try:
        rdir = _remote_occupier_dir(server)
        rscript = posixpath.join(rdir, "bootstrap_worker.sh")
        rtmp = posixpath.join(rdir, f"bootstrap_worker.{int(time.time() * 1000)}.tmp")
        setup_log = posixpath.join(rdir, "setup.log")
        ssh_manager.ensure_remote_dir(server, rdir)
        # Upload to unique temp file then atomically mv -> never corrupts an in-flight bash script!
        ssh_manager.upload_file(server, str(BOOTSTRAP_LOCAL_PATH), rtmp)
        ssh_manager.exec_command(
            server,
            f"chmod +x {shlex.quote(rtmp)} && mv -f {shlex.quote(rtmp)} {shlex.quote(rscript)}",
            timeout=10,
        )
    except Exception as exc:
        msg = f"上传环境自检脚本失败: {exc}"
        db.update_server(sid, {"env_status": "failed", "env_message": msg, "occupancy_error": msg})
        return False, cur_py, msg

    cmd = f"bash {shlex.quote(rscript)} {shlex.quote(rdir)} > {shlex.quote(setup_log)} 2>&1"
    code, _, err = ssh_manager.exec_command(server, cmd, timeout=120)
    _, log_tail, _ = ssh_manager.exec_command(server, f"tail -n 30 {shlex.quote(setup_log)} 2>/dev/null || true", timeout=10)

    resolved_py = ""
    has_libcuda = "LIBCUDA_OK" in (log_tail or "") or "libcuda.so.1) ready" in (log_tail or "")
    for line in (log_tail or "").splitlines():
        if line.startswith("CLUSTERPILOT_PYTHON="):
            resolved_py = line.split("=", 1)[1].strip()

    if code == 0 and resolved_py:
        new_cfg = cfg.model_dump()
        new_cfg["python_path"] = resolved_py
        mode_hint = "CUDA Driver PTX 零依赖就绪" if has_libcuda else "CPU 零依赖就绪"
        msg = f"环境已就绪 ({mode_hint}: {resolved_py})"
        db.update_server(
            sid,
            {
                "occupancy_config": new_cfg,
                "env_status": "ready",
                "env_message": msg,
                "occupancy_status": "monitoring" if cfg.enabled else "stopped",
                "occupancy_error": "",
            },
        )
        return True, resolved_py, msg

    err_summary = (log_tail or err or "未知错误").strip()[-320:]
    msg = f"环境自检失败: {err_summary}"
    db.update_server(sid, {"env_status": "failed", "env_message": msg, "occupancy_status": "error", "occupancy_error": msg})
    return False, cur_py, msg


def push_occupier_config(server: Dict[str, Any]) -> Tuple[bool, str]:
    """Atomically write occupy.config.json on the worker for zero-downtime hot-reload."""
    try:
        cfg = OccupancyConfig(**server.get("occupancy_config", {})).model_dump()
        rdir = _remote_occupier_dir(server)
        cfg_file = posixpath.join(rdir, "occupy.config.json")
        tmp_file = cfg_file + ".tmp"
        b64 = base64.b64encode(json.dumps(cfg).encode("utf-8")).decode("ascii")
        cmd = (
            f"mkdir -p {shlex.quote(rdir)} && "
            f"printf '%s' {shlex.quote(b64)} | base64 -d > {shlex.quote(tmp_file)} && "
            f"mv {shlex.quote(tmp_file)} {shlex.quote(cfg_file)}"
        )
        code, _, err = ssh_manager.exec_command(server, cmd, timeout=10)
        if code != 0:
            return False, f"同步配置失败: {err.strip()}"
        return True, "配置已热更新同步至客机守护进程"
    except Exception as exc:
        return False, f"同步配置失败: {exc}"


def apply_occupancy_config_smoothly(server: Dict[str, Any]) -> Tuple[bool, str]:
    """
    Smoothly transition a server's occupancy daemon to its new configuration:
    - If disabled -> stop daemon cleanly.
    - If already running latest script -> hot-push `occupy.config.json` (zero restart, zero utilization drop!).
    - If running older script -> upgrade & restart once so future changes hot-reload.
    - If not running and server has no active training tasks -> start daemon.
    """
    sid = int(server["id"])
    cfg = OccupancyConfig(**server.get("occupancy_config", {}))
    if server.get("status") != "online":
        return True, "参数已保存，待客机上线后自动生效"

    if not cfg.enabled:
        return stop_occupier(server)

    # Ensure idle_since is set so reconcile_server_occupancy immediately takes over even if bg task races
    if server.get("idle_since") is None:
        db.update_server(sid, {"idle_since": time.time()})

    if db.count_active_tasks_on_server(sid) > 0:
        push_occupier_config(server)
        return True, "参数已保存（当前有训练任务运行中，空闲后按新参数接管）"

    remote_occ = probe_remote_occupier(server)
    is_latest = server.get("occupancy_deployed_hash") == _local_script_hash()
    if remote_occ["alive"] and is_latest:
        return push_occupier_config(server)

    return start_occupier(server, force_deploy=not is_latest)


def deploy_occupier(server: Dict[str, Any], force: bool = False) -> Tuple[bool, str]:
    """Upload occupy_worker.py to the target server if missing or outdated."""
    sid = int(server["id"])
    script_hash = _local_script_hash()
    if not force and server.get("occupancy_deployed_hash") == script_hash:
        # Verify remote file actually exists
        rdir = _remote_occupier_dir(server)
        rfile = posixpath.join(rdir, "occupy_worker.py")
        code, _, _ = ssh_manager.exec_command(server, f"test -f {shlex.quote(rfile)}", timeout=10)
        if code == 0:
            return True, f"占用程序已是最新版本 ({script_hash})"

    db.update_server(sid, {"occupancy_status": "deploying", "occupancy_error": ""})
    try:
        rdir = _remote_occupier_dir(server)
        rfile = posixpath.join(rdir, "occupy_worker.py")
        ssh_manager.ensure_remote_dir(server, rdir)
        ssh_manager.upload_file(server, str(OCCUPIER_LOCAL_PATH), rfile)
        ssh_manager.exec_command(server, f"chmod +x {shlex.quote(rfile)}", timeout=10)
        db.update_server(
            sid,
            {
                "occupancy_deployed_hash": script_hash,
                "occupancy_status": "stopped" if not server.get("occupancy_pid") else server.get("occupancy_status", "stopped"),
                "occupancy_error": "",
            },
        )
        return True, f"占用程序部署成功 ({script_hash})"
    except Exception as exc:
        db.update_server(sid, {"occupancy_status": "error", "occupancy_error": str(exc)})
        return False, f"部署失败: {exc}"


def stop_occupier(server: Dict[str, Any]) -> Tuple[bool, str]:
    """Stop any running occupancy process on the server."""
    sid = int(server["id"])
    pid = server.get("occupancy_pid")
    try:
        rdir = _remote_occupier_dir(server)
        pid_file = posixpath.join(rdir, "occupy.pid")
        kill_cmd = (
            f"if [ -f {shlex.quote(pid_file)} ]; then "
            f"  OPID=$(cat {shlex.quote(pid_file)}); "
            f"  kill -TERM -$OPID 2>/dev/null || kill -TERM $OPID 2>/dev/null || true; "
            f"  sleep 0.5; "
            f"  kill -KILL -$OPID 2>/dev/null || kill -KILL $OPID 2>/dev/null || true; "
            f"  rm -f {shlex.quote(pid_file)}; "
            f"fi; "
        )
        if pid:
            kill_cmd += (
                f"kill -TERM -{int(pid)} 2>/dev/null || kill -TERM {int(pid)} 2>/dev/null || true; "
                f"sleep 0.3; "
                f"kill -KILL -{int(pid)} 2>/dev/null || kill -KILL {int(pid)} 2>/dev/null || true; "
            )
        # Also clean up any stray occupy_worker.py processes in this occupier dir
        # Use [o]ccupy_worker.py regex trick so pkill -f never matches its own `sh -c` shell!
        occ_pattern = posixpath.join(rdir, "[o]ccupy_worker.py")
        kill_cmd += f"pkill -f {shlex.quote(occ_pattern)} 2>/dev/null || true"
        ssh_manager.exec_command(server, kill_cmd, timeout=15)
        db.update_server(
            sid,
            {
                "occupancy_status": "stopped",
                "occupancy_pid": None,
                "occupancy_error": "",
            },
        )
        return True, "占用程序已停止"
    except Exception as exc:
        db.update_server(sid, {"occupancy_error": str(exc)})
        return False, f"停止占用程序失败: {exc}"


def start_occupier(server: Dict[str, Any], force_deploy: bool = False) -> Tuple[bool, str]:
    """Deploy (if needed), auto-configure Python/CUDA env, and launch the occupancy worker."""
    sid = int(server["id"])
    ok, msg = deploy_occupier(server, force=force_deploy)
    if not ok:
        return False, msg

    resolved_py = ""
    # Only run environment check if not already marked ready (checked once on first connect)
    if server.get("env_status") != "ready":
        env_ok, resolved_py, env_msg = ensure_worker_environment(server, auto_install=True)
        if not env_ok:
            return False, env_msg

        # Refresh server config in case ensure_worker_environment updated python_path
        fresh = db.get_server(sid, include_password=True)
        if fresh:
            server = fresh

    # Ensure previous instance is stopped cleanly
    stop_occupier(server)
    push_occupier_config(server)

    cfg = OccupancyConfig(**server.get("occupancy_config", {}))
    try:
        rdir = _remote_occupier_dir(server)
        rfile = posixpath.join(rdir, "occupy_worker.py")
        log_file = posixpath.join(rdir, "occupy.log")
        pid_file = posixpath.join(rdir, "occupy.pid")

        py_bin = resolved_py or cfg.python_path or "python3"
        cmd_list = [
            py_bin,
            rfile,
            "--gpu-enabled", str(1 if cfg.gpu_enabled else 0),
            "--gpu-mem-ratio", str(cfg.gpu_memory_ratio),
            "--gpu-util", str(cfg.gpu_util_target),
            "--gpu-indices", str(cfg.gpu_indices or "auto"),
            "--cpu-enabled", str(1 if cfg.cpu_enabled else 0),
            "--cpu-cores", str(cfg.cpu_cores),
            "--cpu-util", str(cfg.cpu_util_target),
            "--memory-mb", str(cfg.memory_mb),
        ]
        quoted_cmd = " ".join(shlex.quote(x) for x in cmd_list)
        q_log = shlex.quote(log_file)
        q_pid = shlex.quote(pid_file)

        # Pure POSIX launch (works even when system /usr/bin/python3 does not exist and py_bin is standalone)
        launch_sh = (
            f"if command -v setsid >/dev/null 2>&1; then "
            f"  nohup setsid {quoted_cmd} </dev/null > {q_log} 2>&1 & P=$!; "
            f"else "
            f"  nohup {quoted_cmd} </dev/null > {q_log} 2>&1 & P=$!; "
            f"fi; "
            f"echo $P > {q_pid} && echo $P"
        )
        code, out, err = ssh_manager.exec_command(server, launch_sh, timeout=15)
        if code != 0 or not out.strip().splitlines()[-1].strip().isdigit():
            raise RuntimeError(err.strip() or out.strip() or "无法获取占用进程 PID")

        pid = int(out.strip().splitlines()[-1].strip())
        db.update_server(
            sid,
            {
                "occupancy_status": "running",
                "occupancy_pid": pid,
                "occupancy_error": "",
            },
        )
        return True, f"占用程序已启动 (PID: {pid})"
    except Exception as exc:
        db.update_server(sid, {"occupancy_status": "error", "occupancy_error": str(exc)})
        return False, f"启动占用程序失败: {exc}"


def get_occupier_logs(server: Dict[str, Any], lines: int = 80) -> str:
    try:
        rdir = _remote_occupier_dir(server)
        log_file = posixpath.join(rdir, "occupy.log")
        code, out, err = ssh_manager.exec_command(
            server,
            f"if [ -f {shlex.quote(log_file)} ]; then tail -n {int(lines)} {shlex.quote(log_file)}; else echo '(暂无占用程序日志)'; fi",
            timeout=10,
        )
        return out if code == 0 else err
    except Exception as exc:
        return f"获取日志失败: {exc}"


def probe_remote_occupier(server: Dict[str, Any]) -> Dict[str, Any]:
    """
    Accurately discover & verify a running `occupy_worker.py` main daemon on the worker,
    even after SSH disconnects, master restarts, or worker reboots (prevents stale PID mismatch
    and seamlessly re-adopts an already-running daemon).
    Returns {"alive": bool, "pid": Optional[int], "mode": str}.
    """
    rdir = _remote_occupier_dir(server)
    rfile = posixpath.join(rdir, "occupy_worker.py")
    pid_file = posixpath.join(rdir, "occupy.pid")
    state_file = posixpath.join(rdir, "occupy.state")
    q_rfile = shlex.quote(rfile)
    q_pid = shlex.quote(pid_file)
    q_state = shlex.quote(state_file)

    # Single round-trip POSIX + /proc identity check:
    # 1. Check occupy.pid first and verify its /proc/<pid>/cmdline (or ps) matches occupy_worker.py
    # 2. If missing/stale, scan /proc/[0-9]*/cmdline (or ps) for the parent occupy_worker.py process
    #    (ignoring multiprocessing fork children whose command is 'from multiprocessing...')
    probe_sh = (
        f"FOUND_PID=''; "
        f"match_cmd() {{ "
        f"  case \"$1\" in *FOUND_PID*|*check_pid*|*grep*) return 1 ;; esac; "
        f"  printf '%s' \"$1\" | grep -F -- {q_rfile} >/dev/null 2>&1; "
        f"}}; "
        f"check_pid() {{ "
        f"  p=\"$1\"; [ -n \"$p\" ] || return 1; "
        f"  [ \"$p\" = \"$$\" ] || [ \"$p\" = \"$PPID\" ] && return 1; "
        f"  kill -0 \"$p\" 2>/dev/null || return 1; "
        f"  if [ -r \"/proc/$p/cmdline\" ]; then "
        f"    CMD=$(tr '\\0' ' ' < \"/proc/$p/cmdline\" 2>/dev/null); "
        f"    match_cmd \"$CMD\" && return 0; "
        f"  else "
        f"    CMD=$(ps -p \"$p\" -o args= 2>/dev/null); "
        f"    match_cmd \"$CMD\" && return 0; "
        f"  fi; "
        f"  return 1; "
        f"}}; "
        f"if [ -f {q_pid} ]; then "
        f"  CAND=$(cat {q_pid} 2>/dev/null | tr -d '[:space:]'); "
        f"  if check_pid \"$CAND\"; then FOUND_PID=\"$CAND\"; fi; "
        f"fi; "
        f"if [ -z \"$FOUND_PID\" ] && [ -d /proc ]; then "
        f"  for d in /proc/[0-9]*; do "
        f"    p=${{d#/proc/}}; "
        f"    [ \"$p\" = \"$$\" ] || [ \"$p\" = \"$PPID\" ] && continue; "
        f"    if [ -r \"$d/cmdline\" ]; then "
        f"      CMD=$(tr '\\0' ' ' < \"$d/cmdline\" 2>/dev/null); "
        f"      if match_cmd \"$CMD\"; then FOUND_PID=\"$p\"; echo \"$p\" > {q_pid} 2>/dev/null || true; break; fi; "
        f"    fi; "
        f"  done; "
        f"fi; "
        f"if [ -z \"$FOUND_PID\" ]; then "
        f"  P=$(ps -eo pid=,args= 2>/dev/null | grep -F -- {q_rfile} | grep -v 'FOUND_PID' | grep -v 'grep' | awk 'NR==1{{print $1}}'); "
        f"  if [ -n \"$P\" ]; then FOUND_PID=\"$P\"; echo \"$P\" > {q_pid} 2>/dev/null || true; fi; "
        f"fi; "
        f"MODE=$(cat {q_state} 2>/dev/null | tr -d '[:space:]'); "
        f"echo \"${{FOUND_PID:-NONE}}|${{MODE:-}}\""
    )
    code, out, _ = ssh_manager.exec_command(server, probe_sh, timeout=10)
    if code != 0 or not out.strip():
        return {"alive": False, "pid": None, "mode": ""}
    last_line = out.strip().splitlines()[-1]
    pid_part, _, mode_part = last_line.partition("|")
    if pid_part != "NONE" and pid_part.isdigit():
        return {"alive": True, "pid": int(pid_part), "mode": mode_part}
    return {"alive": False, "pid": None, "mode": ""}


def get_bootstrap_logs(server: Dict[str, Any], lines: int = 120) -> str:
    try:
        rdir = _remote_occupier_dir(server)
        log_file = posixpath.join(rdir, "setup.log")
        code, out, err = ssh_manager.exec_command(
            server,
            f"if [ -f {shlex.quote(log_file)} ]; then tail -n {int(lines)} {shlex.quote(log_file)}; else echo '(暂无环境安装日志)'; fi",
            timeout=10,
        )
        return out if code == 0 else err
    except Exception as exc:
        return f"获取环境安装日志失败: {exc}"


def _system_meets_occupancy_target(server: Dict[str, Any], cfg: OccupancyConfig) -> bool:
    """
    Check if the server's current real resource utilization already meets the configured
    occupancy threshold (e.g. an external user or job is already using GPU/CPU).
    When True, we should NOT start the occupancy worker — stay in `monitoring` state!
    """
    metrics = server.get("last_metrics") or {}
    gpus = metrics.get("gpus") or []

    # 1. If GPU occupancy is enabled and the server has GPUs:
    #    If any target GPU is already >= target util OR >= target VRAM ratio, node is already utilized.
    if cfg.gpu_enabled and gpus:
        wanted_str = (cfg.gpu_indices or "auto").strip().lower()
        if wanted_str in ("", "auto", "all"):
            target_gpus = gpus
        else:
            wanted_ids = {int(x.strip()) for x in wanted_str.split(",") if x.strip().isdigit()}
            target_gpus = [g for g in gpus if int(g.get("index", -1)) in wanted_ids] or gpus

        for g in target_gpus:
            util = float(g.get("util_percent", 0))
            mem_used = float(g.get("mem_used_mb", 0))
            mem_total = max(1.0, float(g.get("mem_total_mb", 1)))
            vram_ratio = mem_used / mem_total
            # Require actual GPU compute activity so a 0%-compute idle GPU (or 0% VRAM ratio config)
            # is always taken over within idle_threshold_seconds!
            if util >= cfg.gpu_util_target:
                return True
            if cfg.gpu_memory_ratio > 0.01 and util >= max(5.0, cfg.gpu_util_target * 0.5) and vram_ratio >= cfg.gpu_memory_ratio:
                return True
        return False

    # 2. CPU-only server (or GPU occupancy disabled):
    if cfg.cpu_enabled:
        cpu_pct = float(metrics.get("cpu_percent", 0))
        if cpu_pct >= cfg.cpu_util_target:
            return True

    return False


def reconcile_server_occupancy(server: Dict[str, Any]) -> None:
    """
    Called periodically by the background monitor:
    - If expired -> stop occupier if running.
    - If active training tasks exist -> stop occupier immediately & set status to monitoring/stopped.
    - If disabled -> stop occupier if running.
    - If occupier is NOT running and system resources already meet target -> keep status = 'monitoring' and do NOT occupy.
    - If occupier IS running and external GPU processes appear -> stop occupier and return to 'monitoring'.
    - If resources stay below target for >= idle_threshold_seconds -> auto deploy & start occupier.
    """
    if server.get("status") != "online":
        return

    sid = int(server["id"])
    cfg = OccupancyConfig(**server.get("occupancy_config", {}))
    occ_pid = server.get("occupancy_pid")
    occ_status = server.get("occupancy_status", "stopped")

    # Never keep occupancy running on an expired server
    release_at = server.get("release_at")
    if release_at is not None and time.time() >= float(release_at):
        if occ_status == "running" or occ_pid:
            stop_occupier(server)
        return

    if not cfg.enabled:
        if occ_status in ("running", "monitoring") or occ_pid:
            stop_occupier(server)
        return

    active_tasks = db.list_active_tasks_on_server(sid)
    active_count = len(active_tasks)
    has_gpu_task = any(int(t.get("gpu_count") or 0) > 0 for t in active_tasks)
    gpus = (server.get("last_metrics") or {}).get("gpus") or []
    gpu_actually_busy = any(
        int(g.get("util_percent", 0) or 0) >= 5 or int(g.get("mem_used_mb", 0) or 0) >= 512
        for g in gpus
    )

    if active_count > 0 and has_gpu_task and gpu_actually_busy:
        # Managed GPU task is actively using GPU: clear idle timer and yield 100% immediately
        if server.get("idle_since") is not None:
            db.update_server(sid, {"idle_since": None})
        if occ_status == "running" or occ_pid:
            stop_occupier(server)
        if occ_status != "monitoring":
            db.update_server(sid, {"occupancy_status": "monitoring", "occupancy_error": ""})
        return

    # If a GPU task is running but GPU is completely idle (0% util & <512MB VRAM),
    # use a 30s grace period before starting keepalive occupancy to avoid thrashing during brief model loads.
    effective_idle_threshold = (
        max(cfg.idle_threshold_seconds, 30) if (active_count > 0 and has_gpu_task) else cfg.idle_threshold_seconds
    )

    # Always probe remote worker directly by script identity (`occupy.pid` + `/proc/*/cmdline`).
    # Even if SSH disconnected earlier, master restarted, or DB `occupancy_pid` was lost/stale,
    # this accurately re-adopts an already-running daemon or clears a dead/recycled PID!
    remote_occ = probe_remote_occupier(server)
    if remote_occ["alive"] and remote_occ["pid"]:
        live_pid = int(remote_occ["pid"])
        worker_mode = remote_occ.get("mode", "")
        if worker_mode == "monitoring":
            desired_status = "monitoring"
        elif worker_mode == "occupying":
            desired_status = "running"
        else:
            metrics = server.get("last_metrics") or {}
            proc = ssh_manager.probe_process_tree(
                server,
                live_pid,
                live_pid,
                gpu_procs=metrics.get("gpu_procs") or {},
            )
            has_gpus = bool(metrics.get("gpus"))
            if cfg.gpu_enabled and has_gpus and proc.get("gpu_mem_mb", 0) == 0 and proc.get("cpu_percent", 0.0) < 5.0:
                desired_status = "monitoring"
            else:
                desired_status = "running"

        updates: Dict[str, Any] = {}
        if occ_pid != live_pid:
            updates["occupancy_pid"] = live_pid
        if occ_status != desired_status:
            updates["occupancy_status"] = desired_status
            updates["occupancy_error"] = ""
        if updates:
            db.update_server(sid, updates)
        return

    # Remote occupier is NOT alive: clear stale PID if DB still had one
    if occ_pid is not None:
        db.update_server(sid, {"occupancy_status": "monitoring", "occupancy_pid": None})

    # Occupier is NOT running: check if system resources ALREADY meet occupancy target!
    if _system_meets_occupancy_target(server, cfg):
        updates: Dict[str, Any] = {}
        if server.get("idle_since") is not None:
            updates["idle_since"] = None
        if occ_status != "monitoring":
            updates["occupancy_status"] = "monitoring"
            updates["occupancy_error"] = ""
        if updates:
            db.update_server(sid, updates)
        return

    # Resources are below target: start occupier immediately once idle threshold is met
    now = time.time()
    idle_since = server.get("idle_since")
    if idle_since is None:
        if effective_idle_threshold <= 5:
            start_occupier(server)
            return
        db.update_server(sid, {"idle_since": now, "occupancy_status": "monitoring", "occupancy_error": ""})
        return

    if (now - float(idle_since)) >= effective_idle_threshold:
        start_occupier(server)
    elif occ_status != "monitoring":
        db.update_server(sid, {"occupancy_status": "monitoring", "occupancy_error": ""})
