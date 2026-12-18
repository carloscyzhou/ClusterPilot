from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import posixpath
import re
import shlex
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app import database as db
from app.occupancy import reconcile_server_occupancy, stop_occupier
from app.ssh_manager import ssh_manager

logger = logging.getLogger("clusterpilot.scheduler")


def infer_command_gpu_count(command: str) -> Optional[int]:
    """
    Lightweight heuristic to detect multi-GPU intent in a training command string
    (e.g. torchrun --nproc_per_node=4, deepspeed --num_gpus 4, accelerate --num_processes 4,
    CUDA_VISIBLE_DEVICES=0,1,2,3, mpirun -np 4).
    """
    cmd = (command or "").strip()
    if not cmd:
        return None
    patterns = [
        r"--nproc[_-]per[_-]node(?:=|\s+)(\d+)",
        r"--num[_-]gpus(?:=|\s+)(\d+)",
        r"--num[_-]processes(?:=|\s+)(\d+)",
        r"\bmpirun\b[^\n]*?\s-(?:np|n)\s+(\d+)",
    ]
    for pat in patterns:
        m = re.search(pat, cmd)
        if m:
            val = int(m.group(1))
            if 1 <= val <= 64:
                return val
    m_cvd = re.search(r"CUDA_VISIBLE_DEVICES=([0-9,]+)", cmd)
    if m_cvd:
        ids = [x for x in m_cvd.group(1).split(",") if x.strip().isdigit()]
        if ids:
            return len(ids)
    return None


def normalize_task_resources_from_command(data: Dict[str, Any], explicit_gpu_count: bool = False) -> List[str]:
    """
    Validate/align gpu_count against distributed flags in `command`.
    Returns a list of human-readable warning strings.
    """
    warnings: List[str] = []
    cmd = str(data.get("command") or "")
    inferred = infer_command_gpu_count(cmd)
    cur_gpu = int(data.get("gpu_count", 1) or 0)
    if inferred is not None and inferred > 1:
        if not explicit_gpu_count and cur_gpu == 1:
            data["gpu_count"] = inferred
            cur_gpu = inferred
            warnings.append(f"检测到启动命令包含 {inferred} 卡分布式参数，已自动将 gpu_count 调整为 {inferred}")
        elif cur_gpu != inferred:
            warnings.append(f"启动命令疑似需要 {inferred} 张 GPU，但当前任务配置为 {cur_gpu} 张，请确认是否一致")

    # Also validate gpu_indices vs gpu_count consistency
    raw_idx = str(data.get("gpu_indices") or "").strip()
    if raw_idx and cur_gpu > 0:
        tokens = [x.strip() for x in raw_idx.split(",") if x.strip()]
        if any(not t.isdigit() for t in tokens):
            warnings.append(f"指定的 gpu_indices 格式无效（{raw_idx}），请填写逗号分隔的非负整数")
        elif len(tokens) != cur_gpu:
            warnings.append(f"指定的 gpu_indices（{raw_idx}，共 {len(tokens)} 张）与 gpu_count={cur_gpu} 数量不一致")
    return warnings


def diagnose_unschedulable_task(task: Dict[str, Any], now: Optional[float] = None) -> Optional[str]:
    """
    Diagnose why a queued task cannot currently be scheduled.
    Returns a clear diagnostic message if NO online server can physically satisfy the task
    (so the user/AI agent knows immediately instead of seeing a silent empty error_message),
    or None if the task is simply waiting for busy GPUs/resources to free up.
    """
    ts = now if now is not None else time.time()
    servers = db.list_servers()
    online = [s for s in servers if s.get("status") == "online"]
    if not online:
        return "当前无任何在线客机"

    gpu_count = int(task.get("gpu_count", 0))
    min_mem = int(task.get("min_gpu_mem_mb", 0))
    est_min = int(task.get("estimated_duration_minutes") or 0)
    pref_idx_raw = str(task.get("gpu_indices") or "").strip()

    wanted_ids: Optional[List[int]] = None
    if pref_idx_raw and gpu_count > 0:
        tokens = [x.strip() for x in pref_idx_raw.split(",") if x.strip()]
        if any(not t.isdigit() for t in tokens):
            return f"不可满足：指定的 GPU 编号格式无效（{pref_idx_raw}）"
        wanted_ids = [int(t) for t in tokens]
        if len(wanted_ids) < gpu_count:
            return f"不可满足：指定的 GPU 编号数量（{len(wanted_ids)}）少于请求的 gpu_count（{gpu_count}）"

    if task.get("assign_mode") == "manual":
        tid = task.get("server_id")
        srv = next((s for s in online if int(s["id"]) == int(tid or 0)), None)
        if not srv:
            return f"指定的目标客机 #{tid} 当前离线或不存在"
        online = [srv]
    elif task.get("assign_mode") != "colab":
        # Auto mode only schedules onto non-Colab SSH servers while any SSH node is online;
        # exclude ephemeral Colab instances (which have release_at=None) so lease-overflow
        # and hardware-limit diagnostics remain accurate while a Colab instance is running.
        ssh_online = [s for s in online if str(s.get("provider") or "ssh").lower() != "colab"]
        if ssh_online:
            online = ssh_online

    max_gpus = 0
    max_single_vram = 0
    max_usable_min = 0
    has_unlimited = False
    physically_capable = False
    any_has_wanted_indices = wanted_ids is None
    avail_indices_per_node: List[str] = []

    for s in online:
        gpus = (s.get("last_metrics") or {}).get("gpus") or []
        g_cnt = len(gpus)
        max_gpus = max(max_gpus, g_cnt)
        single_vram = max((int(g.get("mem_total_mb", 0)) for g in gpus), default=0)
        max_single_vram = max(max_single_vram, single_vram)
        gpu_by_idx = {int(g["index"]): g for g in gpus}
        avail_indices_per_node.append(f"{s['name']}:[{','.join(str(i) for i in sorted(gpu_by_idx.keys()))}]")

        fits_deadline, _ = _check_server_deadline_fit(s, est_min, now=ts)
        if s.get("release_at") is None:
            has_unlimited = True
        else:
            rem_s = max(0.0, float(s["release_at"]) - ts - max(0, int(s.get("release_buffer_minutes", 10))) * 60)
            max_usable_min = max(max_usable_min, int(rem_s // 60))

        if wanted_ids is not None:
            has_all_wanted = all(idx in gpu_by_idx for idx in wanted_ids)
            if has_all_wanted:
                any_has_wanted_indices = True
                wanted_mem_ok = all(int(gpu_by_idx[idx].get("mem_total_mb", 0)) >= min_mem for idx in wanted_ids[:gpu_count])
                if fits_deadline and wanted_mem_ok:
                    physically_capable = True
        else:
            gpus_meeting_mem = sum(1 for g in gpus if int(g.get("mem_total_mb", 0)) >= min_mem)
            if fits_deadline and (gpu_count == 0 or gpus_meeting_mem >= gpu_count):
                physically_capable = True

    if physically_capable:
        return None

    reasons: List[str] = []
    if wanted_ids is not None and not any_has_wanted_indices:
        reasons.append(f"指定的 GPU 编号 {wanted_ids} 在在线客机中不存在（可用编号: {', '.join(avail_indices_per_node)}）")
    if gpu_count > max_gpus:
        reasons.append(f"需要单机 {gpu_count} 张 GPU，当前集群单机最多 {max_gpus} 张")
    if gpu_count > 0 and min_mem > max_single_vram:
        reasons.append(f"需要单卡 {min_mem} MB 显存，当前集群最大单卡显存 {max_single_vram} MB")
    if est_min > 0 and not has_unlimited and est_min > max_usable_min:
        reasons.append(f"预计耗时 {est_min} 分钟，超出所有客机最长剩余可用租期（约 {max_usable_min} 分钟）")
    if not reasons:
        reasons.append("当前集群无任何在线客机可同时满足该任务的卡数、编号、显存与租期约束")
    return "不可满足：" + "；".join(reasons)


def _extract_command_for_file(filename: str, remote_file: str, remote_dir: str) -> Optional[str]:
    lower = filename.lower()
    q_file = shlex.quote(remote_file)
    q_dir = shlex.quote(remote_dir)
    if lower.endswith(".zip"):
        return (
            f"(unzip -oq {q_file} -d {q_dir} 2>/dev/null || "
            f"busybox unzip -o {q_file} -d {q_dir} 2>/dev/null || "
            f"python3 -m zipfile -e {q_file} {q_dir})"
        )
    if lower.endswith(".tar.gz") or lower.endswith(".tgz"):
        return f"tar -xzf {q_file} -C {q_dir}"
    if lower.endswith(".tar"):
        return f"tar -xf {q_file} -C {q_dir}"
    return None


def _select_gpus_for_task(
    server: Dict[str, Any],
    gpu_count: int,
    min_gpu_mem_mb: int,
    preferred_indices: str = "",
    exclude_indices: Optional[set] = None,
) -> Optional[Tuple[List[int], List[Dict[str, Any]], int]]:
    """
    Select GPUs for a task using Best-Fit VRAM matching.
    Returns (chosen_indices, chosen_gpu_dicts, total_eligible_free_count) or None.
    """
    if gpu_count <= 0:
        return [], [], 0

    metrics = server.get("last_metrics") or {}
    gpus: List[Dict[str, Any]] = metrics.get("gpus") or []
    if not gpus:
        return None

    allocated = set(db.get_allocated_gpus_on_server(int(server["id"])))
    if exclude_indices:
        allocated |= set(exclude_indices)
    occupier_running = server.get("occupancy_status") == "running"

    # Explicit GPU indices requested by user (e.g. "0,1")
    if preferred_indices.strip():
        wanted = [int(x.strip()) for x in preferred_indices.split(",") if x.strip().isdigit()]
        gpu_by_idx = {int(g["index"]): g for g in gpus}
        if len(wanted) < gpu_count:
            return None
        chosen: List[int] = []
        chosen_objs: List[Dict[str, Any]] = []
        for idx in wanted:
            if idx not in gpu_by_idx or idx in allocated:
                return None
            g = gpu_by_idx[idx]
            avail_mem = int(g.get("mem_total_mb", 0) if occupier_running else g.get("mem_free_mb", 0))
            if avail_mem < min_gpu_mem_mb:
                return None
            chosen.append(idx)
            chosen_objs.append({**g, "_avail_mem": avail_mem})
        total_free = sum(1 for g in gpus if int(g["index"]) not in allocated)
        return chosen[:gpu_count], chosen_objs[:gpu_count], total_free

    # Best-Fit VRAM: pick smallest-sufficient free GPUs to preserve high-VRAM cards for large jobs
    candidates: List[Tuple[int, int, int, Dict[str, Any]]] = []
    for g in gpus:
        idx = int(g["index"])
        if idx in allocated:
            continue
        avail_mem = int(g.get("mem_total_mb", 0) if occupier_running else g.get("mem_free_mb", 0))
        if avail_mem < min_gpu_mem_mb:
            continue
        util = 0 if occupier_running else int(g.get("util_percent", 0))
        if min_gpu_mem_mb > 0:
            # Smallest sufficient VRAM first, then lowest utilization
            candidates.append((avail_mem, util, idx, {**g, "_avail_mem": avail_mem}))
        else:
            # Lowest utilization first, then smallest VRAM to keep 80G cards free
            candidates.append((util, avail_mem, idx, {**g, "_avail_mem": avail_mem}))

    if len(candidates) < gpu_count:
        return None
    candidates.sort(key=lambda x: (x[0], x[1], x[2]))
    picked = candidates[:gpu_count]
    return [c[2] for c in picked], [c[3] for c in picked], len(candidates)


def _check_server_resource_capacity(server: Dict[str, Any], task: Dict[str, Any]) -> bool:
    """
    Automatic system-driven capacity check (replaces manual max_concurrent_tasks limit).
    Ensures CPU cores and system memory are not oversubscribed.
    """
    metrics = server.get("last_metrics") or {}
    mem_pct = float(metrics.get("mem_percent", 0.0))
    cpu_pct = float(metrics.get("cpu_percent", 0.0))
    total_cores = int(metrics.get("cpu_cores") or 0)
    req_gpu = int(task.get("gpu_count", 0))
    req_cpu = max(0, int(task.get("cpu_cores", 1)))

    # Hard memory safety guard (avoid OOMing the host)
    if mem_pct >= 95.0:
        return False

    if req_gpu == 0:
        # CPU-only task: enforce real CPU core budget & load guard
        if cpu_pct >= 92.0:
            return False
        if total_cores > 0:
            alloc_cpu = db.get_allocated_cpu_cores_on_server(int(server["id"]))
            if alloc_cpu + max(1, req_cpu) > total_cores:
                return False
    else:
        # GPU task: soft CPU core guard only when host reports core count and is heavily oversubscribed
        if total_cores > 0 and req_cpu > 0:
            alloc_cpu = db.get_allocated_cpu_cores_on_server(int(server["id"]))
            if alloc_cpu + req_cpu > max(total_cores, int(total_cores * 1.25)):
                return False

    return True


def _check_server_deadline_fit(
    server: Dict[str, Any],
    estimated_duration_minutes: int,
    now: Optional[float] = None,
) -> Tuple[bool, Optional[float]]:
    """
    Check whether a server has enough time before its release_at (minus safety buffer)
    to finish a task of estimated_duration_minutes.
    Returns (fits, slack_seconds). slack_seconds is None when server has no release_at.
    """
    release_at = server.get("release_at")
    if release_at is None:
        return True, None
    ts = now if now is not None else time.time()
    buffer_s = max(0, int(server.get("release_buffer_minutes", 10))) * 60
    remaining_s = float(release_at) - ts
    if remaining_s <= 0:
        return False, None
    usable_s = remaining_s - buffer_s
    if usable_s <= 0:
        return False, None
    needed_s = max(0, int(estimated_duration_minutes or 0)) * 60
    if needed_s > 0:
        if usable_s < needed_s:
            return False, usable_s - needed_s
        return True, usable_s - needed_s
    return True, usable_s


def select_server_for_task(
    task: Dict[str, Any],
    reserved_gpus_by_server: Optional[Dict[int, set]] = None,
    now: Optional[float] = None,
) -> Optional[Tuple[Dict[str, Any], List[int]]]:
    """
    Choose the best server and GPU indices for a queued task using:
    - System-driven real resource capacity (GPU/VRAM/CPU/RAM, no manual concurrency cap)
    - GPU Bin-Packing (anti-fragmentation: preserves untouched multi-GPU hosts for big jobs)
    - Best-Fit VRAM matching (small jobs use smaller VRAM cards first)
    - Deadline-aware packing (short jobs consume expiring hosts first)
    """
    servers = db.list_servers(include_password=True)
    online_servers = [s for s in servers if s.get("status") == "online"]
    est_min = int(task.get("estimated_duration_minutes") or 0)
    gpu_count = int(task.get("gpu_count", 0))
    min_gpu_mem_mb = int(task.get("min_gpu_mem_mb", 0))
    ts = now if now is not None else time.time()

    if task.get("assign_mode") == "manual":
        target_id = task.get("server_id")
        if not target_id:
            return None
        server = next((s for s in online_servers if int(s["id"]) == int(target_id)), None)
        if not server:
            return None
        fits, _ = _check_server_deadline_fit(server, est_min, now=ts)
        if not fits:
            return None
        if not _check_server_resource_capacity(server, task):
            return None
        excl = (reserved_gpus_by_server or {}).get(int(server["id"]))
        picked = _select_gpus_for_task(
            server,
            gpu_count,
            min_gpu_mem_mb,
            task.get("gpu_indices", ""),
            exclude_indices=excl,
        )
        if picked is None:
            return None
        return server, picked[0]

    # Auto assignment: filter by real capacity + GPU + deadline, then score
    scored: List[Tuple[float, Dict[str, Any], List[int]]] = []
    for server in online_servers:
        sid = int(server["id"])
        fits, slack_s = _check_server_deadline_fit(server, est_min, now=ts)
        if not fits:
            continue
        if not _check_server_resource_capacity(server, task):
            continue
        excl = (reserved_gpus_by_server or {}).get(sid)
        picked = _select_gpus_for_task(
            server,
            gpu_count,
            min_gpu_mem_mb,
            task.get("gpu_indices", ""),
            exclude_indices=excl,
        )
        if picked is None:
            continue
        gpu_ids, gpu_objs, eligible_free_count = picked

        metrics = server.get("last_metrics") or {}
        all_gpus = metrics.get("gpus") or []
        total_gpus = len(all_gpus)
        cpu_pct = float(metrics.get("cpu_percent", 20.0))
        mem_pct = float(metrics.get("mem_percent", 20.0))
        active = db.count_active_tasks_on_server(sid)

        # 1. Deadline-aware packing: prefer expiring servers with tighter slack
        if slack_s is not None:
            deadline_penalty = min(slack_s / 3600.0, 24.0) * 1.5
        else:
            deadline_penalty = 36.0 if est_min > 0 else 10.0

        # 2. GPU Bin-Packing (anti-fragmentation) & Best-Fit VRAM
        packing_penalty = 0.0
        vram_penalty = 0.0
        if gpu_count > 0:
            rem_free = max(0, eligible_free_count - gpu_count)
            # Exact-fit (rem_free == 0) gets 0 penalty; leaving stray cards gets penalized
            packing_penalty += rem_free * 8.0
            # Avoid cracking open an untouched multi-GPU machine for a smaller task
            if active == 0 and total_gpus > gpu_count:
                packing_penalty += (total_gpus - gpu_count) * 4.0
            # Best-Fit VRAM: gently prefer smaller sufficient VRAM cards over 80GB cards
            if gpu_objs:
                avg_excess_gb = sum(
                    max(0, int(g.get("_avail_mem", 0)) - min_gpu_mem_mb) for g in gpu_objs
                ) / (len(gpu_objs) * 1024.0)
                vram_penalty = min(avg_excess_gb, 80.0) * 0.35
        else:
            # CPU-only task: strongly prefer CPU-only nodes over GPU nodes to avoid disturbing GPU hosts
            if total_gpus > 0:
                packing_penalty += 25.0 + total_gpus * 5.0

        # 3. Real-time host load tie-breaker
        load_penalty = cpu_pct * 0.25 + mem_pct * 0.25

        total_score = deadline_penalty + packing_penalty + vram_penalty + load_penalty
        scored.append((total_score, server, gpu_ids))

    if not scored:
        return None
    scored.sort(key=lambda x: x[0])
    _, best_server, best_gpus = scored[0]
    return best_server, best_gpus


def launch_task(task: Dict[str, Any], server: Dict[str, Any], gpu_ids: List[int]) -> Tuple[bool, str]:
    """Upload task files (if any), stop idle occupier, and launch the task on the worker."""
    tid = int(task["id"])
    latest_task = db.get_task(tid)
    if not latest_task:
        return False, "任务已删除"
    sid = int(server["id"])
    allocated_str = ",".join(str(i) for i in gpu_ids)

    db.update_task(
        tid,
        {
            "status": "uploading",
            "assigned_server_id": sid,
            "assigned_server_name": str(server.get("name") or ""),
            "allocated_gpus": allocated_str,
            "error_message": "",
            "exit_code": None,
            "finished_at": None,
        },
    )

    is_colab = str(server.get("provider") or "ssh").lower() == "colab"
    cmd_timeout = 30 if is_colab else 15
    max_attempts = 2 if is_colab else 1
    last_exc: Optional[Exception] = None

    for attempt in range(1, max_attempts + 1):
        try:
            # 1. Immediately stop idle occupancy program so training gets full resources
            if server.get("occupancy_status") == "running" or server.get("occupancy_pid"):
                stop_occupier(server)
            db.update_server(sid, {"idle_since": None})

            # 2. Prepare remote task directory
            base_dir = ssh_manager.resolve_remote_path(server, server.get("work_dir", "~/clusterpilot_tasks"))
            remote_dir = posixpath.join(base_dir, f"task_{tid}")
            ssh_manager.ensure_remote_dir(server, remote_dir)

            # 3. Upload code/script package if provided
            upload_path = task.get("upload_path") or ""
            upload_filename = task.get("upload_filename") or ""
            if upload_path and os.path.isfile(upload_path):
                remote_file = posixpath.join(remote_dir, upload_filename or os.path.basename(upload_path))
                ssh_manager.upload_file(server, upload_path, remote_file)
                extract_cmd = _extract_command_for_file(upload_filename or upload_path, remote_file, remote_dir)
                if extract_cmd:
                    code, _, err = ssh_manager.exec_command(server, extract_cmd, timeout=60)
                    if code != 0:
                        raise RuntimeError(f"解压代码包失败: {err.strip()}")
                elif remote_file.endswith(".sh"):
                    ssh_manager.exec_command(server, f"chmod +x {shlex.quote(remote_file)}", timeout=cmd_timeout)

            # 4. Create wrapper script _run.sh
            env_lines: List[str] = []
            env_vars = dict(task.get("env_vars") or {})
            if allocated_str:
                env_vars.setdefault("CUDA_VISIBLE_DEVICES", allocated_str)
            elif int(task.get("gpu_count", 0)) == 0:
                env_vars.setdefault("CUDA_VISIBLE_DEVICES", "")

            for k, v in env_vars.items():
                if k and k.replace("_", "").isalnum():
                    env_lines.append(f"export {k}={shlex.quote(str(v))}")

            exit_file = posixpath.join(remote_dir, "_exit_code")
            log_file = posixpath.join(remote_dir, "_task.log")
            run_script_path = posixpath.join(remote_dir, "_run.sh")

            script_lines = [
                "#!/usr/bin/env bash",
                f"cd {shlex.quote(remote_dir)}",
                *env_lines,
                f"rm -f {shlex.quote(exit_file)}",
                f"{task['command']}",
                "EXIT_CODE=$?",
                f"echo $EXIT_CODE > {shlex.quote(exit_file)}",
                "exit $EXIT_CODE",
            ]
            script_content = "\n".join(script_lines) + "\n"

            # Write _run.sh remotely via base64 (zero python3 dependency on worker)
            b64_script = base64.b64encode(script_content.encode("utf-8")).decode("ascii")
            write_cmd = (
                f"printf '%s' {shlex.quote(b64_script)} | base64 -d > {shlex.quote(run_script_path)} && "
                f"chmod +x {shlex.quote(run_script_path)}"
            )
            code, _, err = ssh_manager.exec_command(server, write_cmd, timeout=cmd_timeout)
            if code != 0:
                raise RuntimeError(f"写入启动脚本失败: {err.strip()}")

            # 5. Launch detached in a new process group without requiring python3 on the worker
            q_dir = shlex.quote(remote_dir)
            q_run = shlex.quote(run_script_path)
            q_log = shlex.quote(log_file)
            launch_cmd = (
                f"cd {q_dir} && "
                f"if command -v setsid >/dev/null 2>&1; then "
                f"  nohup setsid bash {q_run} </dev/null > {q_log} 2>&1 & echo $!; "
                f"else "
                f"  nohup bash {q_run} </dev/null > {q_log} 2>&1 & echo $!; "
                f"fi"
            )
            code, out, err = ssh_manager.exec_command(server, launch_cmd, timeout=cmd_timeout)
            if code != 0 or not out.strip().splitlines()[-1].strip().isdigit():
                raise RuntimeError(f"启动任务失败: {err.strip() or out.strip()}")

            pid = int(out.strip().splitlines()[-1].strip())
            db.update_task(
                tid,
                {
                    "status": "running",
                    "remote_dir": remote_dir,
                    "pid": pid,
                    "pgid": pid,
                    "started_at": time.time(),
                    "error_message": "",
                },
            )
            return True, f"任务已在 {server['name']} 启动 (PID: {pid}, GPUs: {allocated_str or 'CPU'})"
        except Exception as exc:
            last_exc = exc
            if attempt < max_attempts:
                logger.warning("Colab launch attempt %s/%s failed for task %s (%s), retrying...", attempt, max_attempts, tid, exc)
                ssh_manager.close_server(sid)
                time.sleep(2.5)
                continue
            logger.exception("Failed to launch task %s", tid)
            db.update_task(
                tid,
                {
                    "status": "failed",
                    "error_message": str(exc),
                    "finished_at": time.time(),
                },
            )
            return False, str(exc)
    return False, str(last_exc or "启动任务失败")


def _compute_head_reservation(
    head_task: Dict[str, Any],
    now: float,
) -> Optional[Tuple[int, set, Optional[float]]]:
    """
    For EASY Backfilling: when the highest-priority head task cannot launch yet,
    estimate which server can host it earliest and reserve that server's currently-free GPUs
    so long lower-priority tasks don't delay the head task indefinitely.
    Returns (reserved_server_id, reserved_free_gpu_indices, shadow_start_ts) or None.
    """
    req_gpus = int(head_task.get("gpu_count", 0))
    if req_gpus <= 0:
        return None
    est_min = int(head_task.get("estimated_duration_minutes") or 0)
    servers = [s for s in db.list_servers() if s.get("status") == "online"]
    if head_task.get("assign_mode") == "manual" and head_task.get("server_id"):
        servers = [s for s in servers if int(s["id"]) == int(head_task["server_id"])]

    best: Optional[Tuple[float, int, set, Optional[float]]] = None
    for s in servers:
        sid = int(s["id"])
        gpus = (s.get("last_metrics") or {}).get("gpus") or []
        if len(gpus) < req_gpus:
            continue
        fits, _ = _check_server_deadline_fit(s, est_min, now=now)
        if not fits:
            continue
        allocated = set(db.get_allocated_gpus_on_server(sid))
        free_indices = {int(g["index"]) for g in gpus if int(g["index"]) not in allocated}
        need_more = req_gpus - len(free_indices)
        if need_more <= 0:
            continue

        # Estimate earliest time when enough running tasks finish to free `need_more` GPUs
        active_tasks = db.list_active_tasks_on_server(sid)
        release_events: List[Tuple[float, int]] = []
        unknown_end = False
        for t in active_tasks:
            t_gpus = [x for x in str(t.get("allocated_gpus") or "").split(",") if x.strip().isdigit()]
            if not t_gpus:
                continue
            t_est = int(t.get("estimated_duration_minutes") or 0)
            if t_est <= 0:
                unknown_end = True
                continue
            t_start = float(t.get("started_at") or t.get("created_at") or now)
            release_events.append((t_start + t_est * 60.0, len(t_gpus)))

        release_events.sort(key=lambda x: x[0])
        shadow_ts: Optional[float] = None
        freed = 0
        for end_ts, cnt in release_events:
            freed += cnt
            if freed >= need_more:
                shadow_ts = max(now, end_ts)
                break

        if shadow_ts is None and not unknown_end:
            continue

        sort_key = shadow_ts if shadow_ts is not None else float("inf")
        if best is None or sort_key < best[0]:
            best = (sort_key, sid, free_indices, shadow_ts)

    if best is None:
        return None
    return best[1], best[2], best[3]


COLAB_GPU_TIERS = ["H100", "A100", "L4", "G4", "T4"]
COLAB_TIER_HOURLY_CU = {"H100": 22.5, "A100": 11.8, "L4": 4.5, "G4": 2.2, "T4": 1.7, "V5E1": 2.1, "V6E1": 3.5, "NONE": 0.08}


def _detect_colab_gpu_tier(gpu_name: str) -> Optional[str]:
    up = (gpu_name or "").upper()
    for tier in ("H100", "A100", "L4", "T4", "G4"):
        if tier in up:
            return tier
    return None


def _sync_colab_account_ccu(account: Dict[str, Any]) -> None:
    try:
        from app.colab_manager import fetch_account_ccu
        def _persist_acc(aid: int, tok: str, exp: float):
            db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})
        info = fetch_account_ccu(account, persist_cb=_persist_acc)
        db.update_colab_account(int(account["id"]), {**info, "last_synced_at": time.time(), "last_error": ""})
    except Exception as exc:
        logger.debug("Sync Colab CCU for account %s skipped: %s", account.get("email"), exc)


def _sync_task_actual_colab_accel(task: Dict[str, Any], actual_spec: str, requested_spec: str) -> None:
    actual_up = (actual_spec or "").upper().strip()
    req_up = (requested_spec or "").upper().strip()
    if not actual_up:
        return
    updates: Dict[str, Any] = {}
    if (task.get("colab_accelerator") or "").upper() != actual_up:
        updates["colab_accelerator"] = actual_up
        task["colab_accelerator"] = actual_up
    if req_up and req_up not in ("AUTO", actual_up):
        note_tag = f"[自动降级: 请求 {req_up} -> 实际分配 {actual_up}]"
        cur_notes = str(task.get("notes") or "").strip()
        if note_tag not in cur_notes:
            new_notes = f"{note_tag} {cur_notes}".strip()
            updates["notes"] = new_notes
            task["notes"] = new_notes
    if updates:
        db.update_task(int(task["id"]), updates)


def _provision_or_reuse_colab_server(task: Dict[str, Any]) -> Tuple[Optional[Dict[str, Any]], str]:
    """Reuse an idle matching Colab server or provision a fresh one (highest GPU tier first with auto-downgrade)."""
    from app.colab_manager import assign_colab_runtime, is_tpu_accelerator, sort_gpu_tiers

    raw_spec = (task.get("colab_accelerator") or "AUTO").upper().strip()
    high_mem = bool(task.get("colab_high_mem"))
    req_acc_id = task.get("colab_account_id")
    auto_stop = int(task.get("colab_auto_stop_minutes", 2))

    # Pick candidate Google Colab account first so we can use its dynamically synced eligible_gpus
    accounts = db.list_colab_accounts(include_secrets=True)
    creator_uid = task.get("created_by_user_id")
    if creator_uid:
        creator_u = db.get_user(int(creator_uid))
        if creator_u and creator_u.get("role") != "admin":
            vis_cids = db.get_visible_colab_account_ids_for_user(creator_u)
            if vis_cids is not None:
                accounts = [a for a in accounts if int(a["id"]) in vis_cids]

    acc: Optional[Dict[str, Any]] = None
    if req_acc_id:
        acc = db.get_colab_account(int(req_acc_id), include_secrets=True)
    elif accounts:
        accounts.sort(key=lambda a: (float(a.get("current_balance") or 0), -int(a.get("assignments_count") or 0)), reverse=True)
        acc = accounts[0]

    # Build dynamic GPU tier list from synced account eligible_gpus (fallback to COLAB_GPU_TIERS)
    synced_gpus: List[str] = []
    if acc and acc.get("eligible_gpus"):
        synced_gpus = sort_gpu_tiers(list(acc["eligible_gpus"]))
    elif accounts:
        merged_gpus: List[str] = []
        for a in accounts:
            merged_gpus.extend(a.get("eligible_gpus") or [])
        if merged_gpus:
            synced_gpus = sort_gpu_tiers(merged_gpus)
    gpu_tiers = synced_gpus or list(COLAB_GPU_TIERS)

    if raw_spec in ("", "AUTO"):
        candidate_specs = list(gpu_tiers)
    elif raw_spec in gpu_tiers:
        candidate_specs = gpu_tiers[gpu_tiers.index(raw_spec):]
    elif raw_spec != "NONE" and not is_tpu_accelerator(raw_spec, acc.get("eligible_tpus") if acc else None):
        # Brand-new GPU model requested explicitly: try it first, then downgrade through known tiers
        candidate_specs = [raw_spec] + [g for g in gpu_tiers if g != raw_spec]
    else:
        candidate_specs = [raw_spec]

    # 1. Reuse an existing online idle Colab server matching highest available candidate spec
    existing_servers = db.list_servers(include_password=True)
    for spec in candidate_specs:
        for s in existing_servers:
            if s.get("provider") != "colab":
                continue
            if s.get("status") != "online" or not (s.get("colab_endpoint") or "").strip():
                continue
            if (s.get("colab_accelerator") or "").upper() != spec:
                continue
            if req_acc_id and int(s.get("colab_account_id") or 0) != int(req_acc_id):
                continue
            if creator_uid and int(s.get("owner_user_id") or 0) != int(creator_uid):
                continue
            if len(db.list_active_tasks_on_server(int(s["id"]))) == 0:
                _sync_task_actual_colab_accel(task, spec, raw_spec)
                return s, ""

    # 2. Validate selected Google Colab account before provisioning a new VM
    if not accounts and not req_acc_id:
        return None, "不可满足：当前账号权限下无可用的 Google Colab 账号，请在「算力管理」绑定或联系管理员分配资源组"
    if not acc:
        return None, f"不可满足：指定的 Google 账号 ID {req_acc_id} 不存在"

    from app.models import OccupancyConfig
    from app.ssh_manager import generate_ed25519_keypair

    def _persist_acc(aid: int, tok: str, exp: float):
        db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})

    rt = None
    chosen_spec = candidate_specs[0]
    last_err = ""
    for spec in candidate_specs:
        try:
            rt = assign_colab_runtime(acc, spec, high_mem, persist_cb=_persist_acc)
            chosen_spec = spec
            break
        except Exception as exc:
            last_err = str(exc)
            logger.info("Colab assign %s failed, trying lower tier: %s", spec, exc)
    if not rt:
        return None, f"Colab 申请算力失败（已尝试 {' -> '.join(candidate_specs)}）: {last_err}"

    actual_spec = (rt.get("accelerator") or chosen_spec).upper()
    _sync_task_actual_colab_accel(task, actual_spec, raw_spec)
    _sync_colab_account_ccu(acc)

    name = f"colab-{actual_spec.lower()}-t{task['id']}-{int(time.time()) % 1000}"
    kp = generate_ed25519_keypair(comment=name)
    srv = db.create_server({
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
        "colab_accelerator": actual_spec,
        "colab_high_mem": rt["high_mem"],
        "colab_runtime_url": rt["proxy_url"],
        "colab_runtime_token": rt["proxy_token"],
        "colab_token_expires_at": rt["proxy_token_expires_at"],
        "colab_auto_stop_minutes": auto_stop,
        "owner_user_id": task.get("created_by_user_id") or acc.get("owner_user_id"),
        "owner_username": task.get("created_by_username") or acc.get("owner_username") or "",
        "tags": ["Colab", actual_spec] + (["High-RAM"] if rt["high_mem"] else []),
        "notes": f"任务 #{task['id']} 按需创建 ({acc['email']})",
        "occupancy_config": OccupancyConfig(enabled=False).model_dump(),
    })
    full_srv = db.get_server(int(srv["id"]), include_password=True)
    if full_srv:
        full_srv["_freshly_provisioned"] = True
    return full_srv, ""


def _release_unused_colab_server(server: Dict[str, Any]) -> None:
    """Stop & delete a freshly provisioned Colab server if launch failed and no active tasks use it."""
    if not server or str(server.get("provider") or "").lower() != "colab":
        return
    sid = int(server["id"])
    if db.list_active_tasks_on_server(sid):
        return
    ep = (server.get("colab_endpoint") or "").strip()
    acc_id = server.get("colab_account_id")
    acc = db.get_colab_account(int(acc_id), include_secrets=True) if acc_id else None
    if ep and acc:
        try:
            from app.colab_manager import unassign_colab_runtime
            def _persist_acc(aid: int, tok: str, exp: float):
                db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})
            unassign_colab_runtime(acc, ep, persist_cb=_persist_acc)
            _sync_colab_account_ccu(acc)
        except Exception as exc:
            logger.warning("Failed to unassign Colab server %s on launch failure: %s", server.get("name"), exc)
    ssh_manager.close_server(sid)
    db.delete_server(sid)
    logger.info("Auto-released freshly provisioned Colab server %s after launch failure", server.get("name"))


def _reconcile_colab_auto_stop(server: Dict[str, Any], now: float) -> bool:
    """Auto-stop & clean up an idle Colab server once idle for colab_auto_stop_minutes.

    Returns True if the server was stopped and deleted.
    """
    if not server or str(server.get("provider") or "ssh").lower() != "colab":
        return False
    sid = int(server["id"])
    auto_stop_min = int(server.get("colab_auto_stop_minutes") or 0)
    active_cnt = len(db.list_active_tasks_on_server(sid))
    if active_cnt > 0:
        db.update_server(sid, {"idle_since": now})
        return False
    if auto_stop_min <= 0:
        return False
    raw_idle = server.get("idle_since")
    if raw_idle is None:
        # Persist idle start timestamp immediately so subsequent polls accumulate idle time
        # (launch_task clears idle_since=None; without persisting here, short or deleted tasks
        # would leave idle_since=None forever and never trigger auto-stop).
        db.update_server(sid, {"idle_since": now})
        return False
    idle_since = float(raw_idle)
    if (now - idle_since) < auto_stop_min * 60:
        return False
    ep = (server.get("colab_endpoint") or "").strip()
    acc_id = server.get("colab_account_id")
    if ep and acc_id:
        acc = db.get_colab_account(int(acc_id), include_secrets=True)
        if acc:
            from app.colab_manager import unassign_colab_runtime
            def _persist_acc(aid: int, tok: str, exp: float):
                db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})
            try:
                unassign_colab_runtime(acc, ep, persist_cb=_persist_acc)
                _sync_colab_account_ccu(acc)
            except Exception as exc:
                logger.warning("Failed to unassign idle Colab server %s: %s", server.get("name"), exc)
    ssh_manager.close_server(sid)
    db.delete_server(sid)
    logger.info("Auto-stopped and cleaned up idle Colab server %s after %sm", server.get("name"), auto_stop_min)
    return True


def dispatch_queued_tasks() -> int:
    """
    Schedule and launch queued tasks with:
    - Priority + Aging (anti-starvation: +1 effective priority per 30m waiting, capped at +5)
    - EASY Backfilling (blocked head task reserves its target server's free GPUs against
      conflicting long jobs, while allowing short jobs or jobs on other servers to backfill)
    """
    now = time.time()
    queued = db.list_tasks(status="queued")
    if not queued:
        return 0

    def _effective_priority(t: Dict[str, Any]) -> float:
        base = float(t.get("priority", 5))
        wait_min = max(0.0, (now - float(t.get("created_at") or now)) / 60.0)
        return base + min(wait_min / 30.0, 5.0)

    queued.sort(
        key=lambda t: (
            0 if int(t.get("queue_order") or 0) > 0 else 1,
            int(t.get("queue_order") or 0),
            -_effective_priority(t),
            -int(t.get("estimated_duration_minutes", 0)),
            int(t.get("id", 0)),
        )
    )

    dispatched = 0
    head_reservation: Optional[Tuple[int, set, Optional[float]]] = None

    for task in queued:
        if task.get("assign_mode") == "colab":
            colab_srv, err_msg = _provision_or_reuse_colab_server(task)
            if not colab_srv:
                if err_msg and task.get("error_message") != err_msg:
                    db.update_task(int(task["id"]), {"error_message": err_msg})
                continue
            latest_task = db.get_task(int(task["id"]))
            if not latest_task or latest_task.get("status") != "queued":
                if colab_srv.get("_freshly_provisioned"):
                    _release_unused_colab_server(colab_srv)
                continue
            from app.colab_manager import is_tpu_accelerator
            acc_spec = (latest_task.get("colab_accelerator") or "T4").upper()
            gpu_ids = [0] if acc_spec != "NONE" and not is_tpu_accelerator(acc_spec) and int(latest_task.get("gpu_count", 1)) > 0 else []
            ok, _ = launch_task(latest_task, colab_srv, gpu_ids)
            if ok:
                dispatched += 1
            elif colab_srv.get("_freshly_provisioned"):
                _release_unused_colab_server(colab_srv)
            continue

        reserved_map: Optional[Dict[int, set]] = None
        if head_reservation is not None:
            res_sid, res_gpus, shadow_ts = head_reservation
            t_est = int(task.get("estimated_duration_minutes") or 0)
            # If this task is guaranteed to finish before the head task's shadow start time,
            # allow it to backfill even on the reserved GPUs!
            can_finish_before_shadow = (
                shadow_ts is not None
                and t_est > 0
                and (now + t_est * 60.0) <= shadow_ts
            )
            if not can_finish_before_shadow and res_gpus:
                reserved_map = {res_sid: res_gpus}

        picked = select_server_for_task(task, reserved_gpus_by_server=reserved_map, now=now)
        if not picked:
            # If auto mode and all SSH servers are unavailable (none online & non-expired), fallback to Colab
            if task.get("assign_mode") == "auto":
                has_usable_ssh = any(
                    (s.get("provider") or "ssh") != "colab"
                    and s.get("status") == "online"
                    and not s.get("is_expired")
                    for s in db.list_servers()
                )
                if not has_usable_ssh and any(float(a.get("current_balance") or 0) > 0 for a in db.list_colab_accounts()):
                    colab_srv, err_msg = _provision_or_reuse_colab_server(task)
                    if colab_srv:
                        latest_task = db.get_task(int(task["id"]))
                        if not latest_task or latest_task.get("status") != "queued":
                            if colab_srv.get("_freshly_provisioned"):
                                _release_unused_colab_server(colab_srv)
                            continue
                        gpu_ids = [0] if int(latest_task.get("gpu_count", 1)) > 0 else []
                        ok, _ = launch_task(latest_task, colab_srv, gpu_ids)
                        if ok:
                            dispatched += 1
                        elif colab_srv.get("_freshly_provisioned"):
                            _release_unused_colab_server(colab_srv)
                        continue
            # First blocked task establishes the EASY Backfill head reservation
            if head_reservation is None:
                head_reservation = _compute_head_reservation(task, now=now)
            # Persist explicit diagnostic message if physically unsatisfiable on current cluster
            diag = diagnose_unschedulable_task(task, now=now)
            if diag and task.get("error_message") != diag:
                db.update_task(int(task["id"]), {"error_message": diag})
            elif not diag and (task.get("error_message") or "").startswith("不可满足："):
                db.update_task(int(task["id"]), {"error_message": ""})
            continue

        server, gpu_ids = picked
        ok, _ = launch_task(task, server, gpu_ids)
        if ok:
            dispatched += 1
    return dispatched


def control_task(task_id: int, action: str) -> Tuple[bool, str]:
    """Perform start / pause / resume / stop / restart on a task."""
    task = db.get_task(task_id)
    if not task:
        return False, "任务不存在"

    status = task["status"]
    sid = task.get("assigned_server_id")
    server = db.get_server(int(sid), include_password=True) if sid else None

    if action == "start":
        if status in ("running", "uploading"):
            return False, "任务已在运行中"
        if status == "paused":
            return control_task(task_id, "resume")
        db.update_task(task_id, {"status": "queued", "error_message": ""})
        picked = select_server_for_task(db.get_task(task_id) or task)
        if picked:
            return launch_task(db.get_task(task_id) or task, picked[0], picked[1])
        return True, "任务已加入队列，等待可用服务器资源"

    if action == "pause":
        if status != "running" or not server or not task.get("pgid"):
            return False, "仅运行中的任务可以暂停"
        pgid = int(task["pgid"])
        code, _, err = ssh_manager.exec_command(
            server,
            f"kill -STOP -{pgid} 2>/dev/null || kill -STOP {int(task['pid'])}",
            timeout=10,
        )
        if code != 0:
            return False, f"暂停失败: {err.strip()}"
        db.update_task(task_id, {"status": "paused"})
        return True, f"任务已暂停 (PGID: {pgid})"

    if action == "resume":
        if status != "paused" or not server or not task.get("pgid"):
            return False, "仅暂停中的任务可以恢复"
        if server.get("occupancy_status") == "running" or server.get("occupancy_pid"):
            stop_occupier(server)
        pgid = int(task["pgid"])
        code, _, err = ssh_manager.exec_command(
            server,
            f"kill -CONT -{pgid} 2>/dev/null || kill -CONT {int(task['pid'])}",
            timeout=10,
        )
        if code != 0:
            return False, f"恢复失败: {err.strip()}"
        db.update_task(task_id, {"status": "running"})
        return True, f"任务已恢复运行 (PGID: {pgid})"

    if action == "stop":
        if status in ("running", "paused") and server and task.get("pgid"):
            pgid = int(task["pgid"])
            pid = int(task["pid"])
            ssh_manager.exec_command(
                server,
                f"(kill -TERM -{pgid} 2>/dev/null || kill -TERM {pid} 2>/dev/null || true); "
                f"sleep 0.5; "
                f"(kill -KILL -{pgid} 2>/dev/null || kill -KILL {pid} 2>/dev/null || true)",
                timeout=15,
            )
        db.update_task(
            task_id,
            {
                "status": "stopped",
                "finished_at": time.time(),
                "resource_usage": {},
            },
        )
        return True, "任务已停止"

    if action == "restart":
        if status in ("running", "paused"):
            control_task(task_id, "stop")
        db.update_task(
            task_id,
            {
                "status": "queued",
                "pid": None,
                "pgid": None,
                "exit_code": None,
                "error_message": "",
                "started_at": None,
                "finished_at": None,
                "resource_usage": {},
            },
        )
        picked = select_server_for_task(db.get_task(task_id) or task)
        if picked:
            return launch_task(db.get_task(task_id) or task, picked[0], picked[1])
        return True, "任务已重新入队"

    return False, f"不支持的操作: {action}"


def get_task_logs(task_id: int, lines: int = 200) -> Tuple[bool, str]:
    task = db.get_task(task_id)
    if not task:
        return False, "任务不存在"
    sid = task.get("assigned_server_id")
    remote_dir = task.get("remote_dir")
    if not sid or not remote_dir:
        return True, "(任务尚未分发到服务器，暂无日志)"
    server = db.get_server(int(sid), include_password=True)
    if not server:
        return False, "关联服务器不存在"
    log_file = posixpath.join(remote_dir, "_task.log")
    try:
        code, out, err = ssh_manager.exec_command(
            server,
            f"if [ -f {shlex.quote(log_file)} ]; then tail -n {int(lines)} {shlex.quote(log_file)}; else echo '(暂无日志输出)'; fi",
            timeout=15,
        )
        return True, out if code == 0 else err
    except Exception as exc:
        return False, f"读取远程日志失败: {exc}"


def cleanup_task_files(task: Dict[str, Any], clean_remote: bool = True) -> None:
    upload_path = task.get("upload_path") or ""
    if upload_path:
        p = Path(upload_path)
        if p.exists():
            try:
                if p.parent.name.startswith("task_"):
                    shutil.rmtree(p.parent, ignore_errors=True)
                else:
                    p.unlink(missing_ok=True)
            except Exception:
                pass
    if clean_remote and task.get("assigned_server_id") and task.get("remote_dir"):
        server = db.get_server(int(task["assigned_server_id"]), include_password=True)
        if server and server.get("status") == "online":
            try:
                ssh_manager.exec_command(
                    server,
                    f"rm -rf {shlex.quote(task['remote_dir'])}",
                    timeout=15,
                )
            except Exception:
                pass


def poll_server(server: Dict[str, Any]) -> Dict[str, Any]:
    """Poll one server's system metrics, update running tasks, and reconcile idle occupancy."""
    sid = int(server["id"])
    if str(server.get("provider") or "ssh").lower() == "colab" and not (server.get("colab_endpoint") or "").strip():
        if len(db.list_active_tasks_on_server(sid)) == 0:
            ssh_manager.close_server(sid)
            db.delete_server(sid)
        return server
    try:
        try:
            metrics = ssh_manager.probe_system_metrics(server)
        except Exception:
            # Drop potentially stale pooled SSH connection and retry once freshly before marking offline
            ssh_manager.close_server(sid)
            metrics = ssh_manager.probe_system_metrics(server)
        now = time.time()
        gpus = metrics.get("gpus") or []
        gpu_util_avg = round(sum(g.get("util_percent", 0) for g in gpus) / len(gpus), 1) if gpus else 0.0
        total_gpu_mem = sum(g.get("mem_total_mb", 0) for g in gpus)
        used_gpu_mem = sum(g.get("mem_used_mb", 0) for g in gpus)
        gpu_mem_pct = round(100.0 * used_gpu_mem / total_gpu_mem, 1) if total_gpu_mem > 0 else 0.0

        srv_updates: Dict[str, Any] = {
            "status": "online",
            "last_metrics": metrics,
            "last_heartbeat": now,
            "last_error": "",
        }
        is_colab_srv = str(server.get("provider") or "ssh").lower() == "colab"
        detected_tier: Optional[str] = None
        if is_colab_srv and gpus:
            detected_tier = _detect_colab_gpu_tier(str(gpus[0].get("name") or ""))
            old_tier = str(server.get("colab_accelerator") or "").upper()
            if detected_tier and detected_tier != old_tier:
                srv_updates["colab_accelerator"] = detected_tier
                cur_name = str(server.get("name") or "")
                if old_tier and cur_name.startswith(f"colab-{old_tier.lower()}-"):
                    srv_updates["name"] = f"colab-{detected_tier.lower()}-" + cur_name[len(f"colab-{old_tier.lower()}-"):]

        db.update_server(sid, srv_updates)
        db.record_metric_history(
            sid,
            float(metrics.get("cpu_percent", 0.0)),
            float(metrics.get("mem_percent", 0.0)),
            gpu_util_avg,
            gpu_mem_pct,
        )

        # Update running/paused tasks on this server (isolated so a single task probe error never marks server offline)
        gpu_procs = metrics.get("gpu_procs") or {}
        tasks = db.list_tasks(server_id=sid)
        colab_hourly_rate = 0.0
        if is_colab_srv:
            acc_id_for_rate = server.get("colab_account_id")
            acc_obj = db.get_colab_account(int(acc_id_for_rate), include_secrets=True) if acc_id_for_rate else None
            if acc_obj:
                if now - float(acc_obj.get("last_synced_at") or 0) >= 60:
                    _sync_colab_account_ccu(acc_obj)
                    acc_obj = db.get_colab_account(int(acc_id_for_rate)) or acc_obj
                colab_hourly_rate = float(acc_obj.get("consumption_rate_hourly") or 0.0)
            if colab_hourly_rate <= 0:
                eff_tier = (detected_tier or server.get("colab_accelerator") or "T4").upper()
                colab_hourly_rate = COLAB_TIER_HOURLY_CU.get(eff_tier, 1.7)

        for t in tasks:
            if is_colab_srv and detected_tier and t["status"] in ("running", "paused", "queued"):
                _sync_task_actual_colab_accel(t, detected_tier, str(t.get("colab_accelerator") or ""))
            if t["status"] not in ("running", "paused") or not t.get("pid"):
                continue
            try:
                proc = ssh_manager.probe_process_tree(
                    server,
                    int(t["pid"]),
                    int(t["pgid"] or t["pid"]),
                    gpu_procs=gpu_procs,
                )
            except Exception:
                continue
            if proc["alive"]:
                new_status = "paused" if proc["paused"] else "running"
                t_updates: Dict[str, Any] = {
                    "status": new_status,
                    "resource_usage": {
                        "cpu_percent": proc["cpu_percent"],
                        "rss_mb": proc["rss_mb"],
                        "gpu_mem_mb": proc["gpu_mem_mb"],
                        "elapsed": proc["elapsed"],
                        "process_count": proc["process_count"],
                        "updated_at": now,
                    },
                }
                if is_colab_srv and t.get("started_at") and colab_hourly_rate > 0:
                    t_updates["consumed_cu"] = round(max(0.0, (now - float(t["started_at"])) / 3600.0) * colab_hourly_rate, 3)
                db.update_task(int(t["id"]), t_updates)
            else:
                # Process ended; check _exit_code
                exit_code = None
                if t.get("remote_dir"):
                    ef = posixpath.join(t["remote_dir"], "_exit_code")
                    c, out, _ = ssh_manager.exec_command(
                        server,
                        f"cat {shlex.quote(ef)} 2>/dev/null || true",
                        timeout=8,
                    )
                    if c == 0 and out.strip().lstrip("-").isdigit():
                        exit_code = int(out.strip())
                final_status = "completed" if exit_code == 0 else "failed"
                fin_updates: Dict[str, Any] = {
                    "status": final_status,
                    "exit_code": exit_code,
                    "finished_at": now,
                    "resource_usage": {},
                }
                if is_colab_srv and t.get("started_at") and colab_hourly_rate > 0:
                    fin_updates["consumed_cu"] = round(max(0.0, (now - float(t["started_at"])) / 3600.0) * colab_hourly_rate, 3)
                db.update_task(int(t["id"]), fin_updates)

        # Run one-time environment check on first online connect (isolated from online status)
        try:
            fresh_server = db.get_server(sid, include_password=True)
            env_st = (fresh_server or {}).get("env_status")
            stale_checking = env_st == "checking" and (time.time() - float((fresh_server or {}).get("updated_at") or 0)) > 180
            if fresh_server and (env_st in ("pending", "failed", "", None) or stale_checking):
                from app.occupancy import ensure_worker_environment
                ensure_worker_environment(fresh_server, auto_install=True)
                fresh_server = db.get_server(sid, include_password=True)

            # Reconcile idle occupancy program (never run occupancy on Colab to avoid burning Compute Units)
            if fresh_server:
                if str(fresh_server.get("provider") or "ssh").lower() == "colab":
                    if _reconcile_colab_auto_stop(fresh_server, now):
                        return fresh_server
                else:
                    reconcile_server_occupancy(fresh_server)
        except Exception as sub_exc:
            logger.warning("Post-metrics reconcile error on server %s: %s", server.get("name"), sub_exc)

        return db.get_server(sid) or server
    except Exception as exc:
        db.update_server(
            sid,
            {
                "status": "offline",
                "last_error": str(exc),
            },
        )
        # Even if a Colab server's SSH tunnel dropped, still enforce idle auto-stop so it doesn't burn CU
        if str(server.get("provider") or "ssh").lower() == "colab":
            try:
                fresh_offline = db.get_server(sid, include_password=True) or server
                if _reconcile_colab_auto_stop(fresh_offline, time.time()):
                    return fresh_offline
            except Exception as sub_exc:
                logger.warning("Offline Colab auto-stop error on server %s: %s", server.get("name"), sub_exc)
        return db.get_server(sid) or server


def poll_all_servers() -> None:
    servers = db.list_servers(include_password=True)
    if not servers:
        return
    if len(servers) == 1:
        poll_server(servers[0])
    else:
        with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
            list(pool.map(poll_server, servers))
    try:
        from app.mailer import check_and_notify_expiring_servers
        check_and_notify_expiring_servers()
    except Exception:
        pass
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
        list(pool.map(poll_server, servers))
