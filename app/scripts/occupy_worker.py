#!/usr/bin/env python3
"""
ClusterPilot Zero-Dependency Adaptive Resource Occupancy Worker (with Live Hot-Reload)
- GPU: Pure Python `ctypes` + `libcuda.so.1` + embedded PTX kernel (zero PyTorch needed).
  * Closed-loop feedback controller via `nvidia-smi` to hold target GPU compute utilization.
  * Configurable VRAM reservation via `cuMemAlloc_v2` (capped safely below free VRAM).
  * Smoothly hot-reloads parameter changes from `occupy.config.json` with zero downtime!
- CPU/RAM: Low-priority (`nice 10`) adaptive duty-cycled CPU & RAM reservation with dynamic scaling.
- Cleanly releases all GPU/CPU/RAM resources on SIGTERM / SIGINT.
"""
from __future__ import annotations

import argparse
import ctypes
from ctypes import POINTER, byref, c_char_p, c_int, c_size_t, c_uint, c_ulonglong, c_void_p
import json
import multiprocessing as mp
import os
import random
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import Any, Dict, List, Set, Tuple

STOP_EVENT = threading.Event()
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(SCRIPT_DIR, "occupy.state")
CONFIG_FILE = os.path.join(SCRIPT_DIR, "occupy.config.json")

_ACTIVE_GPU_OCCUPY: Set[int] = set()
_CPU_ACTIVE_FLAG = False
_STATE_LOCK = threading.Lock()
_CFG_LOCK = threading.Lock()
LIVE_CFG: Dict[str, Any] = {}

_PTX_BURN_KERNEL = b"""
.version 6.0
.target sm_50
.address_size 64
.visible .entry burn_kernel(.param .u64 out, .param .u32 iters)
{
    .reg .pred %p;
    .reg .b32 %r<10>;
    .reg .b64 %rd<4>;
    ld.param.u64 %rd1, [out];
    ld.param.u32 %r1, [iters];
    mov.u32 %r2, %tid.x;
    mov.u32 %r3, %ctaid.x;
    mov.u32 %r4, %ntid.x;
    mad.lo.u32 %r5, %r3, %r4, %r2;
    mov.u32 %r6, %r5;
    mov.u32 %r7, 0;
L0:
    mad.lo.u32 %r6, %r6, 1664525, 1013904223;
    xor.b32 %r6, %r6, %r7;
    add.u32 %r7, %r7, 1;
    setp.lt.u32 %p, %r7, %r1;
    @%p bra L0;
    mul.wide.u32 %rd2, %r5, 4;
    add.u64 %rd3, %rd1, %rd2;
    st.global.u32 [%rd3], %r6;
    ret;
}
\0"""


def _write_state_file() -> None:
    try:
        with _STATE_LOCK:
            mode = "occupying" if (_ACTIVE_GPU_OCCUPY or _CPU_ACTIVE_FLAG) else "monitoring"
            tmp = STATE_FILE + ".tmp"
            with open(tmp, "w") as f:
                f.write(mode)
            os.replace(tmp, STATE_FILE)
    except Exception:
        pass


def _get_cfg() -> Dict[str, Any]:
    with _CFG_LOCK:
        return dict(LIVE_CFG)


def _handle_signal(signum, _frame):
    print(f"[occupy] Received signal {signum}, shutting down cleanly...", flush=True)
    STOP_EVENT.set()


def _read_system_cpu_percent(sample_s: float = 0.25) -> float:
    if not os.path.exists("/proc/stat"):
        return 0.0
    try:
        def snap():
            with open("/proc/stat") as f:
                parts = [int(x) for x in f.readline().split()[1:]]
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            return idle, sum(parts)
        i1, t1 = snap()
        time.sleep(sample_s)
        i2, t2 = snap()
        dt = max(1, t2 - t1)
        return 100.0 * (1.0 - (i2 - i1) / dt)
    except Exception:
        return 0.0


def _list_all_nvidia_gpus() -> List[int]:
    if not shutil.which("nvidia-smi"):
        return []
    try:
        r = subprocess.run(
            ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5,
        )
        return [int(x.strip()) for x in r.stdout.splitlines() if x.strip().isdigit()]
    except Exception:
        return []


def _gpu_index_allowed(device_idx: int, raw: str) -> bool:
    s = (raw or "auto").strip().lower()
    if s in ("", "auto", "all"):
        return True
    wanted = {int(x.strip()) for x in s.split(",") if x.strip().isdigit()}
    return device_idx in wanted


def _probe_gpu_status(device_idx: int) -> Tuple[int, float]:
    if not shutil.which("nvidia-smi"):
        return 0, 0.0
    util_pct = 0
    vram_ratio = 0.0
    try:
        r = subprocess.run(
            ["nvidia-smi", "-i", str(device_idx), "--query-gpu=utilization.gpu,memory.used,memory.total", "--format=csv,noheader,nounits"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=4,
        )
        line = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            util_pct = int(float(parts[0]))
            used = float(parts[1])
            total = max(1.0, float(parts[2]))
            vram_ratio = used / total
    except Exception:
        pass
    return util_pct, vram_ratio


def _cuda_fn(cuda, name: str, argtypes: list, restype=c_int, prefer_v2: bool = False):
    fn = getattr(cuda, f"{name}_v2", None) if prefer_v2 else None
    if fn is None:
        fn = getattr(cuda, name)
    fn.argtypes = argtypes
    fn.restype = restype
    return fn


def _gpu_driver_worker(device_idx: int) -> None:
    try:
        cuda = ctypes.CDLL("libcuda.so.1")
    except OSError as exc:
        print(f"[occupy][gpu:{device_idx}] Cannot load libcuda.so.1: {exc}", flush=True)
        return

    try:
        cu_init = _cuda_fn(cuda, "cuInit", [c_uint])
        cu_device_get = _cuda_fn(cuda, "cuDeviceGet", [POINTER(c_int), c_int])
        cu_ctx_create = _cuda_fn(cuda, "cuCtxCreate", [POINTER(c_void_p), c_uint, c_int], prefer_v2=True)
        cu_ctx_destroy = _cuda_fn(cuda, "cuCtxDestroy", [c_void_p], prefer_v2=True)
        cu_mem_get_info = _cuda_fn(cuda, "cuMemGetInfo", [POINTER(c_size_t), POINTER(c_size_t)], prefer_v2=True)
        cu_mem_alloc = _cuda_fn(cuda, "cuMemAlloc", [POINTER(c_ulonglong), c_size_t], prefer_v2=True)
        cu_mem_free = _cuda_fn(cuda, "cuMemFree", [c_ulonglong], prefer_v2=True)
        cu_module_load_data = _cuda_fn(cuda, "cuModuleLoadData", [POINTER(c_void_p), c_void_p])
        cu_module_get_fn = _cuda_fn(cuda, "cuModuleGetFunction", [POINTER(c_void_p), c_void_p, c_char_p])
        cu_module_unload = _cuda_fn(cuda, "cuModuleUnload", [c_void_p])
        cu_launch = _cuda_fn(
            cuda,
            "cuLaunchKernel",
            [c_void_p, c_uint, c_uint, c_uint, c_uint, c_uint, c_uint, c_uint, c_void_p, POINTER(c_void_p), c_void_p],
        )
        cu_sync = _cuda_fn(cuda, "cuCtxSynchronize", [])
    except AttributeError as exc:
        print(f"[occupy][gpu:{device_idx}] Missing CUDA driver symbol: {exc}", flush=True)
        return

    def check(rc: int, label: str) -> None:
        if rc != 0:
            raise RuntimeError(f"{label} failed with rc={rc}")

    grid_x = 1024
    block_x = 256
    buf_bytes = grid_x * block_x * 4

    ctx = c_void_p()
    module = c_void_p()
    func = c_void_p()
    out_ptr = c_ulonglong()
    reserve_ptr = c_ulonglong()
    reserved_bytes = 0
    applied_mem_ratio = -1.0
    occupying = False

    def adjust_vram_in_place(want_ratio: float, force: bool = False) -> None:
        nonlocal reserve_ptr, reserved_bytes, applied_mem_ratio
        free_b = c_size_t()
        total_b = c_size_t()
        has_mem_info = (cu_mem_get_info(byref(free_b), byref(total_b)) == 0 and total_b.value > 0)

        # Autonomous offline memory protection: if external workloads consume VRAM
        # and free VRAM drops below 10% of total, immediately release/shrink our reservation.
        if has_mem_info and reserve_ptr.value:
            headroom_min = max(256 * 1024 * 1024, int(total_b.value * 0.10))
            if free_b.value < headroom_min:
                try:
                    cu_mem_free(reserve_ptr)
                except Exception:
                    pass
                reserve_ptr = c_ulonglong()
                reserved_bytes = 0
                applied_mem_ratio = 0.0
                print(
                    f"[occupy][gpu:{device_idx}] Low free VRAM ({free_b.value // (1024 * 1024)} MB), "
                    f"yielded VRAM reservation automatically",
                    flush=True,
                )
                return

        # Re-check whether we should re-allocate after previous yield or config change
        want_b = int(total_b.value * max(0.0, min(0.90, want_ratio))) if has_mem_info else 0
        need_rebalance = force or abs(want_ratio - applied_mem_ratio) >= 0.02
        if not need_rebalance and has_mem_info and want_ratio > 0.01:
            # If previously shrunk/yielded and enough VRAM is now free, smoothly restore target ratio
            headroom_safe = max(256 * 1024 * 1024, int(total_b.value * 0.12))
            if reserved_bytes < int(want_b * 0.85) and (free_b.value + reserved_bytes) > (want_b + headroom_safe):
                need_rebalance = True
        if not need_rebalance:
            return

        if reserve_ptr.value:
            try:
                cu_mem_free(reserve_ptr)
            except Exception:
                pass
            reserve_ptr = c_ulonglong()
            reserved_bytes = 0

        alloc_mb = 0
        if want_ratio > 0.01 and cu_mem_get_info(byref(free_b), byref(total_b)) == 0 and total_b.value > 0:
            want_b = int(total_b.value * max(0.0, min(0.90, want_ratio)))
            headroom = max(256 * 1024 * 1024, int(total_b.value * 0.10))
            max_safe = max(0, free_b.value - headroom)
            safe_b = min(want_b, int(free_b.value * 0.85), max_safe)
            if safe_b > 16 * 1024 * 1024:
                if cu_mem_alloc(byref(reserve_ptr), safe_b) == 0:
                    reserved_bytes = safe_b
                    alloc_mb = safe_b // (1024 * 1024)
        applied_mem_ratio = (reserved_bytes / total_b.value) if (has_mem_info and total_b.value > 0) else want_ratio
        print(f"[occupy][gpu:{device_idx}] Adjusted VRAM reservation -> ~{alloc_mb} MB (target={want_ratio:.2f})", flush=True)

    def release_ctx():
        nonlocal ctx, module, func, out_ptr, reserve_ptr, reserved_bytes, occupying, applied_mem_ratio
        if reserve_ptr.value:
            try:
                cu_mem_free(reserve_ptr)
            except Exception:
                pass
            reserve_ptr = c_ulonglong()
        reserved_bytes = 0
        if out_ptr.value:
            try:
                cu_mem_free(out_ptr)
            except Exception:
                pass
            out_ptr = c_ulonglong()
        if module.value:
            try:
                cu_module_unload(module)
            except Exception:
                pass
            module = c_void_p()
        if ctx.value:
            try:
                cu_ctx_destroy(ctx)
            except Exception:
                pass
            ctx = c_void_p()
        func = c_void_p()
        applied_mem_ratio = -1.0
        if occupying:
            occupying = False
            _ACTIVE_GPU_OCCUPY.discard(device_idx)
            _write_state_file()
            print(f"[occupy][gpu:{device_idx}] Yielded GPU resources -> monitoring", flush=True)

    def acquire_ctx(mem_ratio: float, target_util_pct: int):
        nonlocal ctx, module, func, out_ptr, occupying
        check(cu_init(0), "cuInit")
        dev = c_int()
        check(cu_device_get(byref(dev), int(device_idx)), "cuDeviceGet")
        check(cu_ctx_create(byref(ctx), 0, dev), "cuCtxCreate")
        check(cu_module_load_data(byref(module), c_char_p(_PTX_BURN_KERNEL)), "cuModuleLoadData")
        check(cu_module_get_fn(byref(func), module, b"burn_kernel"), "cuModuleGetFunction")
        check(cu_mem_alloc(byref(out_ptr), buf_bytes), "cuMemAlloc(out)")
        adjust_vram_in_place(mem_ratio)
        occupying = True
        _ACTIVE_GPU_OCCUPY.add(device_idx)
        _write_state_file()
        print(f"[occupy][gpu:{device_idx}] CUDA PTX burner active (target util={target_util_pct}%)", flush=True)

    duty_cycle = 0.30
    iters = 200_000
    max_iters = 200_000_000
    last_sample = 0.0
    high_load_streak = 0

    try:
        while not STOP_EVENT.is_set():
            cfg = _get_cfg()
            gpu_on = bool(cfg.get("gpu_enabled", True)) and _gpu_index_allowed(device_idx, str(cfg.get("gpu_indices", "auto")))
            target_util_pct = max(5, min(95, int(cfg.get("gpu_util_target", 30))))
            target_util = target_util_pct / 100.0
            mem_ratio = max(0.0, min(0.95, float(cfg.get("gpu_memory_ratio", 0.05))))

            if not gpu_on:
                if occupying:
                    release_ctx()
                STOP_EVENT.wait(2.0)
                continue

            now = time.monotonic()
            if now - last_sample >= 2.0:
                last_sample = now
                util_pct, _ = _probe_gpu_status(device_idx)
                observed_util = util_pct / 100.0

                if not occupying:
                    if util_pct < target_util_pct:
                        high_load_streak = 0
                        duty_cycle = target_util
                        acquire_ctx(mem_ratio, target_util_pct)
                else:
                    # Hot-adjust VRAM reservation if user changed slider
                    adjust_vram_in_place(mem_ratio)
                    # Smooth closed-loop duty-cycle transition to new target_util
                    error = target_util - observed_util
                    duty_cycle = min(max(duty_cycle + 0.65 * error, 0.01), 0.96)
                    if observed_util >= target_util + 0.12 and duty_cycle <= 0.05:
                        high_load_streak += 1
                        if high_load_streak >= 3:
                            release_ctx()
                            high_load_streak = 0
                    else:
                        high_load_streak = 0
                        if observed_util >= target_util + 0.04:
                            duty_cycle = min(duty_cycle, target_util * 0.5)

            if occupying and func.value:
                out_arg = c_ulonglong(out_ptr.value)
                iters_arg = c_uint(iters)
                kargs = (c_void_p * 2)(
                    ctypes.cast(byref(out_arg), c_void_p),
                    ctypes.cast(byref(iters_arg), c_void_p),
                )
                t0 = time.perf_counter()
                check(cu_launch(func, grid_x, 1, 1, block_x, 1, 1, 0, None, kargs, None), "cuLaunchKernel")
                check(cu_sync(), "cuCtxSynchronize")
                compute_t = time.perf_counter() - t0

                if compute_t < 0.02 and iters < max_iters:
                    iters = min(iters * 2, max_iters)
                elif compute_t > 0.20 and iters > 1000:
                    iters = max(iters // 2, 1000)

                rest_t = compute_t * max(0.0, 1.0 - duty_cycle) / max(duty_cycle, 1e-3)
                rest_t *= 1.0 + random.uniform(-0.05, 0.05)
                if rest_t > 0.002:
                    STOP_EVENT.wait(min(rest_t, 2.0))
            else:
                STOP_EVENT.wait(1.5)
    except Exception as exc:
        print(f"[occupy][gpu:{device_idx}] CUDA driver burner error: {exc}", flush=True)
    finally:
        release_ctx()


def _cpu_worker(shared_target_util, pause_flag, stop_flag) -> None:
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    try:
        os.nice(10)
    except OSError:
        pass
    cycle = 0.2
    x = 1.0001
    while not stop_flag.is_set():
        if pause_flag.is_set():
            time.sleep(0.5)
            continue
        duty = max(0.05, min(0.95, int(shared_target_util.value) / 100.0))
        busy_time = cycle * duty
        sleep_time = cycle * (1.0 - duty)
        t_end = time.perf_counter() + busy_time
        while time.perf_counter() < t_end:
            x = (x * 1.000001) % 100000.0 + 1.0
        if sleep_time > 0.001:
            time.sleep(sleep_time)


def main() -> None:
    global _CPU_ACTIVE_FLAG
    parser = argparse.ArgumentParser(description="ClusterPilot Zero-Dependency Adaptive Occupancy Worker")
    parser.add_argument("--gpu-enabled", type=int, default=1)
    parser.add_argument("--gpu-mem-ratio", type=float, default=0.05)
    parser.add_argument("--gpu-util", type=int, default=30)
    parser.add_argument("--gpu-indices", type=str, default="auto")
    parser.add_argument("--cpu-enabled", type=int, default=1)
    parser.add_argument("--cpu-cores", type=int, default=2)
    parser.add_argument("--cpu-util", type=int, default=25)
    parser.add_argument("--memory-mb", type=int, default=512)
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    try:
        os.nice(10)
    except OSError:
        pass

    with _CFG_LOCK:
        LIVE_CFG.update(
            {
                "gpu_enabled": bool(args.gpu_enabled),
                "gpu_memory_ratio": float(args.gpu_mem_ratio),
                "gpu_util_target": int(args.gpu_util),
                "gpu_indices": str(args.gpu_indices),
                "cpu_enabled": bool(args.cpu_enabled),
                "cpu_cores": int(args.cpu_cores),
                "cpu_util_target": int(args.cpu_util),
                "memory_mb": int(args.memory_mb),
            }
        )

    last_cfg_mtime = 0.0

    def reload_config_if_changed() -> bool:
        nonlocal last_cfg_mtime
        if not os.path.isfile(CONFIG_FILE):
            return False
        try:
            st = os.stat(CONFIG_FILE)
            if st.st_mtime <= last_cfg_mtime:
                return False
            last_cfg_mtime = st.st_mtime
            with open(CONFIG_FILE, "r") as f:
                data = json.load(f)
            with _CFG_LOCK:
                for k in (
                    "gpu_enabled",
                    "gpu_memory_ratio",
                    "gpu_util_target",
                    "gpu_indices",
                    "cpu_enabled",
                    "cpu_cores",
                    "cpu_util_target",
                    "memory_mb",
                ):
                    if k in data:
                        LIVE_CFG[k] = data[k]
            print(f"[occupy] Hot-reloaded config: {LIVE_CFG}", flush=True)
            return True
        except Exception as exc:
            print(f"[occupy] Config hot-reload error: {exc}", flush=True)
            return False

    reload_config_if_changed()
    cfg0 = _get_cfg()
    print(f"[occupy] Starting hot-reloadable worker pid={os.getpid()} cfg={cfg0}", flush=True)

    ram_holder = None
    applied_ram_mb = 0
    cpu_procs: List[Tuple[mp.Process, Any]] = []
    mp_pause = mp.Event()
    shared_cpu_util = mp.Value("i", int(cfg0["cpu_util_target"]))

    def _read_mem_mb() -> Tuple[int, int]:
        """Return (avail_mb, total_mb) from /proc/meminfo, or (0, 0) if unavailable."""
        try:
            total_kb = 0
            avail_kb = 0
            free_kb = 0
            with open("/proc/meminfo") as f:
                for line in f:
                    if line.startswith("MemTotal:"):
                        total_kb = int(line.split()[1])
                    elif line.startswith("MemAvailable:"):
                        avail_kb = int(line.split()[1])
                    elif line.startswith("MemFree:"):
                        free_kb = int(line.split()[1])
            return (avail_kb or free_kb) // 1024, total_kb // 1024
        except Exception:
            return 0, 0

    def reconcile_cpu_and_ram():
        global _CPU_ACTIVE_FLAG
        nonlocal ram_holder, applied_ram_mb
        c = _get_cfg()
        cpu_on = bool(c.get("cpu_enabled", True))
        want_cores = max(0, min(int(c.get("cpu_cores", 2)), os.cpu_count() or 1)) if cpu_on else 0
        want_util = max(5, min(95, int(c.get("cpu_util_target", 25))))
        want_ram = max(0, int(c.get("memory_mb", 512))) if cpu_on else 0

        shared_cpu_util.value = want_util

        # Scale CPU worker processes up or down dynamically
        while len(cpu_procs) > want_cores:
            proc, p_stop = cpu_procs.pop()
            p_stop.set()
            proc.terminate()
            proc.join(timeout=1.0)
        while len(cpu_procs) < want_cores:
            p_stop = mp.Event()
            proc = mp.Process(target=_cpu_worker, args=(shared_cpu_util, mp_pause, p_stop), daemon=True)
            proc.start()
            cpu_procs.append((proc, p_stop))

        # Autonomous RAM headroom protection (works offline without master server)
        avail_mb, total_mb = _read_mem_mb()
        effective_ram = 0 if mp_pause.is_set() else want_ram
        if total_mb > 0 and effective_ram > 0:
            headroom_mb = max(512, int(total_mb * 0.15))
            # Available RAM if we released our current reservation
            virtual_avail = avail_mb + applied_ram_mb
            max_safe_ram = max(0, virtual_avail - headroom_mb)
            if avail_mb < headroom_mb and applied_ram_mb > 0:
                effective_ram = min(effective_ram, max_safe_ram)
            else:
                effective_ram = min(effective_ram, max_safe_ram)

        # Resize RAM allocation dynamically if changed significantly (>= 32MB or toggled to 0)
        if (effective_ram == 0 and applied_ram_mb > 0) or abs(effective_ram - applied_ram_mb) >= 32:
            ram_holder = None
            applied_ram_mb = 0
            if effective_ram > 0:
                try:
                    sz = effective_ram * 1024 * 1024
                    ram_holder = bytearray(sz)
                    for i in range(0, sz, 4096):
                        ram_holder[i] = 1
                    applied_ram_mb = effective_ram
                    print(f"[occupy][ram] Adjusted RAM reservation -> {effective_ram} MB (target={want_ram} MB)", flush=True)
                except Exception as exc:
                    print(f"[occupy][ram] Allocation failed: {exc}", flush=True)
            else:
                print("[occupy][ram] Released RAM reservation -> 0 MB", flush=True)

        _CPU_ACTIVE_FLAG = bool(cpu_on and want_cores > 0 and not mp_pause.is_set())
        _write_state_file()

    # Initial CPU check
    if cfg0["cpu_enabled"]:
        cur_cpu = _read_system_cpu_percent(0.2)
        if cur_cpu >= int(cfg0["cpu_util_target"]):
            mp_pause.set()
            print(f"[occupy][cpu] System CPU already {cur_cpu:.1f}%; monitoring mode", flush=True)
    reconcile_cpu_and_ram()

    # Spawn adaptive worker thread per detected NVIDIA GPU
    gpu_threads: List[threading.Thread] = []
    all_gpus = _list_all_nvidia_gpus()
    for idx in all_gpus:
        t = threading.Thread(target=_gpu_driver_worker, args=(idx,), daemon=True)
        t.start()
        gpu_threads.append(t)

    # Main loop: watch occupy.config.json every 2s & adapt CPU pause state
    tick = 0
    while not STOP_EVENT.is_set():
        STOP_EVENT.wait(2.0)
        if STOP_EVENT.is_set():
            break
        if reload_config_if_changed():
            reconcile_cpu_and_ram()

        tick += 1
        if tick % 2 == 0:
            c = _get_cfg()
            if c.get("cpu_enabled"):
                target_c = int(c.get("cpu_util_target", 25))
                cur_cpu = _read_system_cpu_percent(0.2)
                if mp_pause.is_set():
                    if cur_cpu < max(5, target_c - 5):
                        mp_pause.clear()
                else:
                    if cur_cpu > target_c + 20:
                        mp_pause.set()
                reconcile_cpu_and_ram()

    for proc, p_stop in cpu_procs:
        p_stop.set()
        proc.terminate()
    for proc, _ in cpu_procs:
        proc.join(timeout=2.0)
    for t in gpu_threads:
        t.join(timeout=3.0)
    ram_holder = None
    try:
        os.remove(STATE_FILE)
    except OSError:
        pass
    print("[occupy] Exited cleanly.", flush=True)
    sys.exit(0)


if __name__ == "__main__":
    main()
