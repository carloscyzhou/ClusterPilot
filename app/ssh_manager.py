from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import posixpath
import shlex
import socket
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import paramiko
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from app.config import SSH_TIMEOUT


def _open_proxy_socket(
    proxy_url: str,
    target_host: str,
    target_port: int,
    timeout: float = 12.0,
    proxy_username: str = "",
    proxy_password: str = "",
) -> socket.socket:
    """
    Zero-dependency TCP tunnel through an HTTP CONNECT or SOCKS5 proxy for SSH connections.
    Supports both explicit username/password credentials and embedded user:pass@ URLs.
    """
    raw = (proxy_url or "").strip()
    if not raw:
        raise ValueError("已启用网络代理，但未配置代理地址（如 http://127.0.0.1:7890 或 socks5://127.0.0.1:1080）")
    if "://" not in raw:
        raw = "http://" + raw
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "http").lower()
    p_host = parsed.hostname
    p_port = parsed.port or (1080 if scheme.startswith("socks") else 8080)
    auth_user = (proxy_username or "").strip() or (parsed.username or "")
    auth_pass = proxy_password if proxy_password else (parsed.password or "")
    if not p_host:
        raise ValueError(f"无效的代理地址: {proxy_url}")

    sock = socket.create_connection((p_host, int(p_port)), timeout=timeout)
    sock.settimeout(timeout)
    try:
        if scheme.startswith("socks5"):
            # RFC 1928 / RFC 1929 SOCKS5 handshake
            if auth_user:
                sock.sendall(b"\x05\x02\x00\x02")
            else:
                sock.sendall(b"\x05\x01\x00")
            resp = sock.recv(2)
            if len(resp) < 2 or resp[0] != 5:
                raise RuntimeError("SOCKS5 代理握手失败")
            method = resp[1]
            if method == 2:
                u = auth_user.encode("utf-8")
                pw = auth_pass.encode("utf-8")
                sock.sendall(bytes([1, len(u)]) + u + bytes([len(pw)]) + pw)
                auth_r = sock.recv(2)
                if len(auth_r) < 2 or auth_r[1] != 0:
                    raise RuntimeError("SOCKS5 代理身份认证失败")
            elif method != 0:
                raise RuntimeError(f"SOCKS5 代理不支持的认证方式: {method}")

            host_b = target_host.encode("utf-8")
            req = b"\x05\x01\x00\x03" + bytes([len(host_b)]) + host_b + struct.pack("!H", int(target_port))
            sock.sendall(req)
            hdr = sock.recv(4)
            if len(hdr) < 4 or hdr[1] != 0:
                raise RuntimeError(f"SOCKS5 代理连接目标失败 (code={hdr[1] if len(hdr) >= 2 else '?'})")
            atyp = hdr[3]
            if atyp == 1:
                sock.recv(4 + 2)
            elif atyp == 3:
                dlen = sock.recv(1)[0]
                sock.recv(dlen + 2)
            elif atyp == 4:
                sock.recv(16 + 2)
            return sock

        # HTTP CONNECT tunnel
        headers = [f"CONNECT {target_host}:{int(target_port)} HTTP/1.1", f"Host: {target_host}:{int(target_port)}"]
        if auth_user:
            cred = f"{auth_user}:{auth_pass}".encode("utf-8")
            headers.append("Proxy-Authorization: Basic " + base64.b64encode(cred).decode("ascii"))
        req_str = "\r\n".join(headers) + "\r\n\r\n"
        sock.sendall(req_str.encode("utf-8"))
        buf = b""
        while b"\r\n\r\n" not in buf and len(buf) < 8192:
            chunk = sock.recv(1024)
            if not chunk:
                break
            buf += chunk
        first_line = buf.split(b"\r\n", 1)[0].decode("latin1", errors="replace")
        if " 200 " not in first_line:
            raise RuntimeError(f"HTTP 代理隧道建立失败: {first_line or '无响应'}")
        return sock
    except Exception:
        try:
            sock.close()
        except Exception:
            pass
        raise


# Pure POSIX shell + awk fallback when remote host has NO python3 installed yet
_METRICS_PROBE_SH = r"""
HOSTNAME_VAL=$(hostname 2>/dev/null || uname -n)
OS_VAL="$(uname -s 2>/dev/null) $(uname -r 2>/dev/null)"
CORES=$(nproc 2>/dev/null || grep -c '^processor' /proc/cpuinfo 2>/dev/null || echo 1)
LOAD_RAW=$(awk '{printf "%s,%s,%s", $1, $2, $3}' /proc/loadavg 2>/dev/null || echo "0,0,0")
UPTIME_VAL=$(awk '{printf "%d", $1}' /proc/uptime 2>/dev/null || echo 0)

CPU_PCT="0.0"
if [ -r /proc/stat ]; then
  S1=$(awk '/^cpu /{idle=$5+$6; total=0; for(i=2;i<=NF;i++) total+=$i; print idle, total}' /proc/stat)
  sleep 0.15 2>/dev/null || sleep 1
  S2=$(awk '/^cpu /{idle=$5+$6; total=0; for(i=2;i<=NF;i++) total+=$i; print idle, total}' /proc/stat)
  CPU_PCT=$(awk -v s1="$S1" -v s2="$S2" 'BEGIN{split(s1,a," "); split(s2,b," "); dt=b[2]-a[2]; if(dt<=0) dt=1; printf "%.1f", 100.0*(1.0-(b[1]-a[1])/dt)}')
fi

MEM_INFO=$(awk '
  /^MemTotal:/ {t=$2}
  /^MemAvailable:/ {a=$2}
  /^MemFree:/ {f=$2}
  END {
    if(t<=0) {print "0 0 0.0"; exit}
    av = (a>0 ? a : f);
    u = t - av; if(u<0) u=0;
    printf "%d %d %.1f", int(t/1024), int(u/1024), 100.0*u/t
  }' /proc/meminfo 2>/dev/null || echo "0 0 0.0")
MEM_TOTAL=$(echo "$MEM_INFO" | awk '{print $1}')
MEM_USED=$(echo "$MEM_INFO" | awk '{print $2}')
MEM_PCT=$(echo "$MEM_INFO" | awk '{print $3}')

DISK_INFO=$(df -Pk "$HOME" 2>/dev/null | awk 'NR==2 {t=$2/1048576; u=$3/1048576; p=(t>0?100.0*u/t:0); printf "%.1f %.1f %.1f", t, u, p}')
[ -z "$DISK_INFO" ] && DISK_INFO="0.0 0.0 0.0"
DISK_TOTAL=$(echo "$DISK_INFO" | awk '{print $1}')
DISK_USED=$(echo "$DISK_INFO" | awk '{print $2}')
DISK_PCT=$(echo "$DISK_INFO" | awk '{print $3}')

GPUS_JSON="[]"
GPU_PROCS_JSON="{}"
if command -v nvidia-smi >/dev/null 2>&1; then
  GPUS_JSON=$(nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits 2>/dev/null | awk -F',' '
    BEGIN {printf "["}
    NF>=6 {
      gsub(/^[ \t]+|[ \t]+$/, "", $1); gsub(/^[ \t]+|[ \t]+$/, "", $2); gsub(/"/, "", $2);
      gsub(/^[ \t]+|[ \t]+$/, "", $3); gsub(/^[ \t]+|[ \t]+$/, "", $4);
      gsub(/^[ \t]+|[ \t]+$/, "", $5); gsub(/^[ \t]+|[ \t]+$/, "", $6); gsub(/^[ \t]+|[ \t]+$/, "", $7);
      u=int($4); t=int($5); f=t-u; if(f<0) f=0;
      pw=($7+0); temp=int($6+0); util=int($3+0);
      if(n++>0) printf ",";
      printf "{\"index\":%d,\"name\":\"%s\",\"util_percent\":%d,\"mem_used_mb\":%d,\"mem_total_mb\":%d,\"mem_free_mb\":%d,\"temperature_c\":%d,\"power_w\":%.1f}", int($1), $2, util, u, t, f, temp, pw
    }
    END {printf "]"}')
  GPU_PROCS_JSON=$(nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits 2>/dev/null | awk -F',' '
    BEGIN {printf "{"}
    NF>=2 {
      gsub(/^[ \t]+|[ \t]+$/, "", $1); gsub(/^[ \t]+|[ \t]+$/, "", $2);
      if($1 ~ /^[0-9]+$/) { m[$1]+=int($2+0) }
    }
    END {
      i=0;
      for(p in m) { if(i++>0) printf ","; printf "\"%s\":%d", p, m[p] }
      printf "}"
    }')
fi

printf '{"hostname":"%s","os":"%s","cpu_cores":%d,"cpu_percent":%s,"load_avg":[%s],"mem_total_mb":%s,"mem_used_mb":%s,"mem_percent":%s,"disk_total_gb":%s,"disk_used_gb":%s,"disk_percent":%s,"uptime_seconds":%s,"gpus":%s,"gpu_procs":%s}\n' \
  "$HOSTNAME_VAL" "$OS_VAL" "$CORES" "$CPU_PCT" "$LOAD_RAW" "$MEM_TOTAL" "$MEM_USED" "$MEM_PCT" "$DISK_TOTAL" "$DISK_USED" "$DISK_PCT" "$UPTIME_VAL" "$GPUS_JSON" "$GPU_PROCS_JSON"
"""
_METRICS_PROBE_SCRIPT = r"""
import hashlib
import json, os, platform, shutil, subprocess, time

def run(cmd):
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5)
        return r.stdout.strip()
    except Exception:
        return ""

res = {
    "hostname": platform.node(),
    "os": f"{platform.system()} {platform.release()}",
    "cpu_cores": os.cpu_count() or 1,
    "cpu_percent": 0.0,
    "load_avg": [0.0, 0.0, 0.0],
    "mem_total_mb": 0,
    "mem_used_mb": 0,
    "mem_percent": 0.0,
    "disk_total_gb": 0.0,
    "disk_used_gb": 0.0,
    "disk_percent": 0.0,
    "uptime_seconds": 0,
    "gpus": [],
    "gpu_procs": {}
}

try:
    la = os.getloadavg()
    res["load_avg"] = [round(la[0], 2), round(la[1], 2), round(la[2], 2)]
except Exception:
    pass

# CPU percent via /proc/stat delta (Linux) or top (macOS)
if os.path.exists("/proc/stat"):
    def read_cpu():
        with open("/proc/stat") as f:
            parts = [int(x) for x in f.readline().split()[1:]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return idle, sum(parts)
    try:
        i1, t1 = read_cpu()
        time.sleep(0.15)
        i2, t2 = read_cpu()
        dt = max(1, t2 - t1)
        res["cpu_percent"] = round(100.0 * (1.0 - (i2 - i1) / dt), 1)
    except Exception:
        pass
else:
    # macOS fallback
    out = run("ps -A -o %cpu | awk '{s+=$1} END {print s}'")
    try:
        res["cpu_percent"] = round(min(100.0, float(out) / max(1, res["cpu_cores"])), 1)
    except Exception:
        pass

# Memory via /proc/meminfo (Linux) or vm_stat (macOS)
if os.path.exists("/proc/meminfo"):
    mem = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k.strip()] = int(v.strip().split()[0])
        total_kb = mem.get("MemTotal", 0)
        avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
        used_kb = max(0, total_kb - avail_kb)
        res["mem_total_mb"] = total_kb // 1024
        res["mem_used_mb"] = used_kb // 1024
        if total_kb > 0:
            res["mem_percent"] = round(100.0 * used_kb / total_kb, 1)
    except Exception:
        pass
else:
    try:
        total_b = int(run("sysctl -n hw.memsize") or 0)
        res["mem_total_mb"] = total_b // (1024 * 1024)
        vm = run("vm_stat")
        pages_active = 0
        pages_wired = 0
        for line in vm.splitlines():
            if "Pages active:" in line:
                pages_active = int(line.split(":")[1].strip().rstrip("."))
            elif "Pages wired down:" in line:
                pages_wired = int(line.split(":")[1].strip().rstrip("."))
        used_mb = ((pages_active + pages_wired) * 4096) // (1024 * 1024)
        res["mem_used_mb"] = used_mb
        if res["mem_total_mb"] > 0:
            res["mem_percent"] = round(100.0 * used_mb / res["mem_total_mb"], 1)
    except Exception:
        pass

# Uptime
if os.path.exists("/proc/uptime"):
    try:
        with open("/proc/uptime") as f:
            res["uptime_seconds"] = int(float(f.read().split()[0]))
    except Exception:
        pass

# Disk
try:
    du = shutil.disk_usage(os.path.expanduser("~"))
    res["disk_total_gb"] = round(du.total / (1024 ** 3), 1)
    res["disk_used_gb"] = round(du.used / (1024 ** 3), 1)
    if du.total > 0:
        res["disk_percent"] = round(100.0 * du.used / du.total, 1)
except Exception:
    pass

# NVIDIA GPUs
if shutil.which("nvidia-smi"):
    out = run("nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw --format=csv,noheader,nounits")
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 6:
            try:
                idx = int(parts[0])
                mem_used = int(float(parts[3]))
                mem_total = int(float(parts[4]))
                power = 0.0
                if len(parts) >= 7:
                    try:
                        power = round(float(parts[6]), 1)
                    except Exception:
                        power = 0.0
                res["gpus"].append({
                    "index": idx,
                    "name": parts[1],
                    "util_percent": int(float(parts[2])),
                    "mem_used_mb": mem_used,
                    "mem_total_mb": mem_total,
                    "mem_free_mb": max(0, mem_total - mem_used),
                    "temperature_c": int(float(parts[5])) if parts[5].replace('.', '', 1).isdigit() else 0,
                    "power_w": power,
                })
            except Exception:
                pass
    pout = run("nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits")
    for line in pout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 2 and parts[0].isdigit():
            try:
                pid = str(int(parts[0]))
                mb = int(float(parts[1]))
                res["gpu_procs"][pid] = res["gpu_procs"].get(pid, 0) + mb
            except Exception:
                pass

print(json.dumps(res))
"""


def load_private_key(key_text: str, passphrase: str = "") -> paramiko.PKey:
    """Parse an OpenSSH/PEM private key string (Ed25519 / RSA / ECDSA) into a Paramiko PKey."""
    raw = (key_text or "").strip()
    if not raw:
        raise ValueError("SSH 私钥不能为空")
    pwd = passphrase if passphrase else None
    key_classes = []
    for cls_name in ("Ed25519Key", "RSAKey", "ECDSAKey"):
        cls = getattr(paramiko, cls_name, None)
        if cls is not None:
            key_classes.append(cls)
    last_err: Optional[Exception] = None
    for cls in key_classes:
        try:
            return cls.from_private_key(io.StringIO(raw), password=pwd)
        except paramiko.PasswordRequiredException:
            raise ValueError("该 SSH 私钥已加密，请填写私钥口令 (Passphrase)")
        except paramiko.SSHException as exc:
            last_err = exc
            if "incorrect" in str(exc).lower() or "passphrase" in str(exc).lower() or "decrypt" in str(exc).lower():
                raise ValueError("SSH 私钥口令 (Passphrase) 不正确")
    raise ValueError(f"无法解析 SSH 私钥（支持 Ed25519 / RSA / ECDSA OpenSSH/PEM 格式）: {last_err or ''}")


def generate_ed25519_keypair(comment: str = "clusterpilot") -> Dict[str, str]:
    """Generate a fresh OpenSSH Ed25519 key pair (private key PEM + authorized_keys public key)."""
    priv = ed25519.Ed25519PrivateKey.generate()
    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_openssh = priv.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    ).decode("utf-8")
    safe_comment = "".join(ch for ch in (comment or "clusterpilot") if ch.isalnum() or ch in ("-", "_", "@", "."))[:48] or "clusterpilot"
    pkey = load_private_key(priv_pem)
    fp = "SHA256:" + base64.b64encode(hashlib.sha256(pkey.asbytes()).digest()).decode("ascii").rstrip("=")
    return {
        "private_key": priv_pem,
        "public_key": f"{pub_openssh} {safe_comment}",
        "fingerprint": fp,
    }


class SSHManager:
    """Thread-safe SSH connection manager using password authentication."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._clients: Dict[int, Tuple[paramiko.SSHClient, str]] = {}

    def _conn_fingerprint(self, server: Dict[str, Any]) -> str:
        provider = str(server.get("provider") or "ssh").lower()
        if provider == "colab":
            ep = (server.get("colab_endpoint") or "").strip()
            rt_url = (server.get("colab_runtime_url") or "").strip()
            return f"colab:{ep}:{rt_url}:{server.get('proxy_id') or 0}"
        auth_type = str(server.get("auth_type") or "password").lower()
        pw = server.get("password", "") or ""
        key_txt = server.get("ssh_private_key", "") or ""
        passphrase = server.get("ssh_key_passphrase", "") or ""
        cred_raw = f"{auth_type}:{key_txt}:{passphrase}" if auth_type == "key" else f"{auth_type}:{pw}"
        pw_hash = hashlib.sha256(cred_raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        use_proxy = 1 if (server.get("use_proxy") or server.get("proxy_id")) else 0
        proxy_url = (server.get("proxy_url") or "").strip()
        p_user = (server.get("proxy_username") or "").strip()
        p_pw_hash = hashlib.sha256((server.get("proxy_password") or "").encode("utf-8", errors="replace")).hexdigest()[:8]
        return f"{server['host']}:{server['port']}:{server['username']}:{pw_hash}:p{use_proxy}:{proxy_url}:{p_user}:{p_pw_hash}"

    def _connect(self, server: Dict[str, Any]) -> paramiko.SSHClient:
        client = paramiko.SSHClient()
        # Always accept & refresh host key on every connect (supports multiple workers sharing the same IP/jump host)
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        connect_sock = None
        provider = str(server.get("provider") or "ssh").lower()

        if provider == "colab":
            from app import database as db
            from app.colab_manager import open_colab_ssh_socket, pubkey_from_private_pem, refresh_runtime_proxy_info

            ep = (server.get("colab_endpoint") or "").strip()
            if not ep:
                raise RuntimeError("Colab 实例未启动")
            rt_url = (server.get("colab_runtime_url") or "").strip()
            rt_tok = (server.get("colab_runtime_token") or "").strip()
            rt_exp = float(server.get("colab_token_expires_at") or 0)
            acc = db.get_colab_account(int(server["colab_account_id"]), include_secrets=True) if server.get("colab_account_id") else None
            if (not rt_url or not rt_tok or rt_exp < time.time() + 60) and acc:
                def _persist_acc(aid: int, tok: str, exp: float):
                    db.update_colab_account(aid, {"access_token": tok, "token_expires_at": exp})
                refreshed = refresh_runtime_proxy_info(acc, ep, persist_cb=_persist_acc)
                if refreshed:
                    rt_url = refreshed["proxy_url"]
                    rt_tok = refreshed["proxy_token"]
                    rt_exp = refreshed["proxy_token_expires_at"]
                    db.update_server(int(server["id"]), {
                        "colab_runtime_url": rt_url,
                        "colab_runtime_token": rt_tok,
                        "colab_token_expires_at": rt_exp,
                    })
            if not rt_url or not rt_tok:
                raise RuntimeError("Colab 运行时令牌已失效，请重新启动实例")

            pkey = load_private_key(server.get("ssh_private_key", ""), server.get("ssh_key_passphrase", ""))
            pubkey = pubkey_from_private_pem(server.get("ssh_private_key", ""), server.get("ssh_key_passphrase", ""))
            p_url = (server.get("proxy_url") or (acc.get("proxy_url") if acc else "") or "").strip()
            p_user = (server.get("proxy_username") or (acc.get("proxy_username") if acc else "") or "").strip()
            p_pw = server.get("proxy_password") or (acc.get("proxy_password") if acc else "") or ""
            colab_timeout = max(SSH_TIMEOUT, 30)
            connect_sock = open_colab_ssh_socket(
                rt_url,
                rt_tok,
                pubkey,
                proxy_url=p_url,
                proxy_username=p_user,
                proxy_password=p_pw,
                timeout=colab_timeout,
            )
            try:
                client.connect(
                    hostname="colab-runtime",
                    port=22,
                    username=server.get("username") or "root",
                    pkey=pkey,
                    sock=connect_sock,
                    timeout=colab_timeout,
                    auth_timeout=colab_timeout,
                    banner_timeout=colab_timeout,
                    allow_agent=False,
                    look_for_keys=False,
                )
            except Exception:
                try:
                    connect_sock.close()
                except Exception:
                    pass
                raise
            transport = client.get_transport()
            if transport:
                transport.set_keepalive(25)
            return client

        if server.get("use_proxy") or server.get("proxy_id"):
            proxy_url = (
                (server.get("proxy_url") or "").strip()
                or os.environ.get("CLUSTERPILOT_PROXY", "").strip()
                or os.environ.get("ALL_PROXY", "").strip()
                or os.environ.get("HTTPS_PROXY", "").strip()
                or os.environ.get("HTTP_PROXY", "").strip()
            )
            connect_sock = _open_proxy_socket(
                proxy_url,
                server["host"],
                int(server.get("port", 22)),
                timeout=SSH_TIMEOUT,
                proxy_username=(server.get("proxy_username") or "").strip(),
                proxy_password=(server.get("proxy_password") or ""),
            )
        auth_type = str(server.get("auth_type") or "password").lower()
        connect_kwargs: Dict[str, Any] = {
            "hostname": server["host"],
            "port": int(server.get("port", 22)),
            "username": server["username"],
            "sock": connect_sock,
            "timeout": SSH_TIMEOUT,
            "auth_timeout": SSH_TIMEOUT,
            "banner_timeout": SSH_TIMEOUT,
            "allow_agent": False,
            "look_for_keys": False,
        }
        if auth_type == "key":
            pkey = load_private_key(
                server.get("ssh_private_key", ""),
                server.get("ssh_key_passphrase", ""),
            )
            connect_kwargs["pkey"] = pkey
        else:
            connect_kwargs["password"] = server.get("password", "")
        try:
            client.connect(**connect_kwargs)
        except Exception:
            if connect_sock is not None:
                try:
                    connect_sock.close()
                except Exception:
                    pass
            raise
        transport = client.get_transport()
        if transport:
            transport.set_keepalive(30)
            try:
                key = transport.get_remote_server_key()
                if key and server.get("id"):
                    fp_hex = key.get_fingerprint().hex()
                    if fp_hex and fp_hex != (server.get("ssh_fingerprint") or ""):
                        from app import database as _db
                        _db.update_server(int(server["id"]), {"ssh_fingerprint": fp_hex})
            except Exception:
                pass
        return client

    def get_client(self, server: Dict[str, Any]) -> paramiko.SSHClient:
        sid = int(server["id"])
        fp = self._conn_fingerprint(server)
        with self._lock:
            entry = self._clients.get(sid)
            if entry is not None:
                client, old_fp = entry
                transport = client.get_transport()
                if old_fp == fp and transport is not None and transport.is_active():
                    return client
                try:
                    client.close()
                except Exception:
                    pass
                self._clients.pop(sid, None)

        client = self._connect(server)
        with self._lock:
            self._clients[sid] = (client, fp)
        return client

    def close_server(self, server_id: int) -> None:
        with self._lock:
            entry = self._clients.pop(server_id, None)
            if entry:
                try:
                    entry[0].close()
                except Exception:
                    pass

    def close_all(self) -> None:
        with self._lock:
            for _, (client, _) in list(self._clients.items()):
                try:
                    client.close()
                except Exception:
                    pass
            self._clients.clear()

    def test_connection(self, server: Dict[str, Any]) -> Tuple[bool, str, float]:
        t0 = time.perf_counter()
        try:
            client = self._connect(server)
            _, stdout, _ = client.exec_command("echo ok", timeout=SSH_TIMEOUT)
            out = stdout.read().decode("utf-8", errors="replace").strip()
            client.close()
            latency_ms = round((time.perf_counter() - t0) * 1000, 1)
            if out == "ok":
                return True, f"连接成功 ({latency_ms} ms)", latency_ms
            return True, f"已连接 ({latency_ms} ms)", latency_ms
        except Exception as exc:
            return False, str(exc), 0.0

    def exec_command(
        self,
        server: Dict[str, Any],
        command: str,
        timeout: int = 30,
    ) -> Tuple[int, str, str]:
        sid = int(server["id"])
        with self._lock:
            had_cached = sid in self._clients
        try:
            client = self.get_client(server)
            _, stdout, stderr = client.exec_command(command, timeout=timeout)
            stdout.channel.settimeout(timeout)
            stderr.channel.settimeout(timeout)
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            code = stdout.channel.recv_exit_status()
            return code, out, err
        except (paramiko.SSHException, OSError):
            self.close_server(sid)
            if not had_cached:
                # Fresh connection already failed; fail fast instead of doubling timeout
                raise
            # Cached socket went stale: retry once with fresh connection
            client = self.get_client(server)
            _, stdout, stderr = client.exec_command(command, timeout=timeout)
            stdout.channel.settimeout(timeout)
            stderr.channel.settimeout(timeout)
            out = stdout.read().decode("utf-8", errors="replace")
            err = stderr.read().decode("utf-8", errors="replace")
            code = stdout.channel.recv_exit_status()
            return code, out, err

    def resolve_remote_path(self, server: Dict[str, Any], path: str) -> str:
        if path.startswith("~"):
            code, out, _ = self.exec_command(server, "echo $HOME", timeout=10)
            home = out.strip() if code == 0 and out.strip() else "/root"
            if path == "~":
                return home
            if path.startswith("~/"):
                return posixpath.join(home, path[2:])
        return path

    def ensure_remote_dir(self, server: Dict[str, Any], remote_dir: str) -> str:
        resolved = self.resolve_remote_path(server, remote_dir)
        code, _, err = self.exec_command(server, f"mkdir -p {shlex.quote(resolved)}", timeout=15)
        if code != 0:
            raise RuntimeError(f"创建远程目录失败: {err.strip()}")
        return resolved

    def upload_file(self, server: Dict[str, Any], local_path: str, remote_path: str, normalize_lf: Optional[bool] = None) -> str:
        resolved = self.resolve_remote_path(server, remote_path)
        parent = posixpath.dirname(resolved)
        if parent:
            self.ensure_remote_dir(server, parent)
        if normalize_lf is None:
            normalize_lf = str(local_path).lower().endswith((".sh", ".py"))
        client = self.get_client(server)
        sftp = client.open_sftp()
        try:
            if normalize_lf:
                with open(local_path, "rb") as f:
                    raw = f.read().replace(b"\r\n", b"\n")
                sftp.putfo(io.BytesIO(raw), resolved)
            else:
                sftp.put(local_path, resolved)
        finally:
            sftp.close()
        return resolved

    def _find_remote_python_expr(self, server: Dict[str, Any]) -> str:
        """Shell snippet that resolves any available Python binary (system, occupier venv, or conda)."""
        cfg_py = ((server.get("occupancy_config") or {}).get("python_path") or "").strip()
        cand_prefix = f"{shlex.quote(cfg_py)} " if cfg_py and cfg_py != "python3" else ""
        return (
            f"PY_BIN=''; "
            f"for c in {cand_prefix}\"$HOME/clusterpilot_tasks/_occupier/.venv/bin/python\" "
            f"\"$HOME/clusterpilot_tasks/_occupier/py_env/bin/python\" "
            f"\"$(command -v python3 2>/dev/null)\" \"$(command -v python 2>/dev/null)\" "
            f"/opt/conda/bin/python3 /usr/local/bin/python3; do "
            f"  if [ -n \"$c\" ] && [ -x \"$c\" ]; then PY_BIN=\"$c\"; break; fi; "
            f"done"
        )

    def probe_system_metrics(self, server: Dict[str, Any]) -> Dict[str, Any]:
        find_py = self._find_remote_python_expr(server)
        cmd = (
            f"{find_py}; "
            f"if [ -n \"$PY_BIN\" ]; then \"$PY_BIN\" -c {shlex.quote(_METRICS_PROBE_SCRIPT)}; "
            f"else sh -c {shlex.quote(_METRICS_PROBE_SH)}; fi"
        )
        code, out, err = self.exec_command(server, cmd, timeout=15)
        if code != 0 or not out.strip():
            raise RuntimeError(f"系统状态采集失败: {err.strip() or out.strip()}")
        data = json.loads(out.strip().splitlines()[-1])
        return data

    def probe_process_tree(
        self,
        server: Dict[str, Any],
        pid: int,
        pgid: Optional[int] = None,
        gpu_procs: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """Inspect a remote process group's alive/paused state and resource usage."""
        target_pgid = pgid or pid
        # Query all processes in the process group (Linux & macOS compatible ps)
        cmd = (
            f"ps -eo pid,pgid,stat,pcpu,rss,etime 2>/dev/null | "
            f"awk -v g={int(target_pgid)} -v p={int(pid)} "
            f"'$2==g || $1==p {{print $1\"|\"$3\"|\"$4\"|\"$5\"|\"$6}}'"
        )
        code, out, _ = self.exec_command(server, cmd, timeout=10)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
        if code != 0 or not lines:
            return {
                "alive": False,
                "paused": False,
                "cpu_percent": 0.0,
                "rss_mb": 0.0,
                "gpu_mem_mb": 0,
                "elapsed": "",
                "process_count": 0,
            }

        total_cpu = 0.0
        total_rss_kb = 0.0
        total_gpu_mb = 0
        all_stopped = True
        elapsed = ""
        gpu_map = gpu_procs or {}

        for ln in lines:
            parts = ln.split("|")
            if len(parts) < 5:
                continue
            p_pid, stat, pcpu, rss, etime = parts[0], parts[1], parts[2], parts[3], parts[4]
            if not stat.startswith("T"):
                all_stopped = False
            try:
                total_cpu += float(pcpu)
            except ValueError:
                pass
            try:
                total_rss_kb += float(rss)
            except ValueError:
                pass
            if p_pid in gpu_map:
                total_gpu_mb += int(gpu_map[p_pid])
            if not elapsed:
                elapsed = etime

        return {
            "alive": True,
            "paused": all_stopped,
            "cpu_percent": round(total_cpu, 1),
            "rss_mb": round(total_rss_kb / 1024.0, 1),
            "gpu_mem_mb": total_gpu_mb,
            "elapsed": elapsed,
            "process_count": len(lines),
        }

    def probe_top_processes(self, server: Dict[str, Any], limit: int = 35) -> List[Dict[str, Any]]:
        """Return top remote processes sorted by GPU VRAM, CPU%, and RAM descending.
        Uses `ps` when available and falls back to pure-Python `/proc` scanning on Linux."""
        probe = r"""
import hashlib
import json, os, pwd, shutil, subprocess, time

gpu_map = {}
gpu_util_map = {}
if shutil.which("nvidia-smi"):
    try:
        r = subprocess.run(
            "nvidia-smi --query-compute-apps=pid,used_gpu_memory --format=csv,noheader,nounits",
            shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5
        )
        for ln in r.stdout.splitlines():
            parts = [p.strip() for p in ln.split(",")]
            if len(parts) >= 2 and parts[0].isdigit():
                pid = int(parts[0])
                mb = int(float(parts[1]))
                gpu_map[pid] = gpu_map.get(pid, 0) + mb
    except Exception:
        pass
    try:
        r_pmon = subprocess.run(
            "nvidia-smi pmon -c 1",
            shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=5
        )
        for ln in r_pmon.stdout.splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            parts = s.split()
            # Format: gpu pid type sm mem enc dec command
            if len(parts) >= 4 and parts[1].isdigit():
                pid = int(parts[1])
                sm = int(parts[3]) if parts[3].isdigit() else 0
                gpu_util_map[pid] = max(gpu_util_map.get(pid, 0), sm)
    except Exception:
        pass

procs = []

# Strategy 1: Standard ps (GNU procps or BSD/macOS) — include ppid & pgid so child/grandchild task processes are tagged!
for ps_cmd in (
    "ps -eo pid,ppid,pgid,user,stat,pcpu,pmem,rss,etime,args --no-headers",
    "ps -eo pid,ppid,pgid,user,stat,pcpu,pmem,rss,etime,command",
):
    if procs:
        break
    try:
        r = subprocess.run(ps_cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6)
        if r.returncode != 0 or not r.stdout.strip():
            continue
        for ln in r.stdout.splitlines():
            parts = ln.strip().split(None, 9)
            if len(parts) < 10 or not parts[0].isdigit():
                continue
            pid = int(parts[0])
            ppid = int(parts[1]) if parts[1].isdigit() else 0
            pgid = int(parts[2]) if parts[2].isdigit() else 0
            try:
                pcpu = float(parts[5])
                pmem = float(parts[6])
                rss_mb = round(int(parts[7]) / 1024.0, 1)
            except Exception:
                continue
            cmd = parts[9]
            if "ps -eo pid," in cmd or "nvidia-smi --query-compute-apps" in cmd:
                continue
            procs.append({
                "pid": pid,
                "ppid": ppid,
                "pgid": pgid,
                "user": parts[3],
                "stat": parts[4],
                "cpu_percent": round(pcpu, 1),
                "mem_percent": round(pmem, 1),
                "rss_mb": rss_mb,
                "gpu_mem_mb": gpu_map.get(pid, 0),
                "gpu_util_percent": gpu_util_map.get(pid, 0),
                "elapsed": parts[8],
                "command": cmd[:260],
            })
    except Exception:
        pass

# Strategy 2: Pure Python /proc fallback (works in minimal containers without procps)
if not procs and os.path.isdir("/proc"):
    mem_total_kb = 1
    uptime_s = 0.0
    clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"]) if hasattr(os, "sysconf") else 100
    try:
        with open("/proc/meminfo") as f:
            for ln in f:
                if ln.startswith("MemTotal:"):
                    mem_total_kb = max(1, int(ln.split()[1]))
                    break
    except Exception:
        pass
    try:
        with open("/proc/uptime") as f:
            uptime_s = float(f.read().split()[0])
    except Exception:
        pass

    my_pid = os.getpid()
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid == my_pid:
            continue
        pdir = f"/proc/{pid}"
        try:
            with open(f"{pdir}/stat") as f:
                stat_raw = f.read()
            rparen = stat_raw.rfind(")")
            if rparen < 0:
                continue
            comm = stat_raw[stat_raw.find("(") + 1 : rparen]
            rest = stat_raw[rparen + 2 :].split()
            state = rest[0]
            ppid_val = int(rest[1]) if len(rest) > 1 and rest[1].isdigit() else 0
            pgid_val = int(rest[2]) if len(rest) > 2 and rest[2].isdigit() else 0
            utime = int(rest[11])
            stime = int(rest[12])
            starttime = int(rest[19])
            elapsed_s = max(1.0, uptime_s - (starttime / clk_tck))
            cpu_pct = round(100.0 * ((utime + stime) / clk_tck) / elapsed_s, 1)

            rss_kb = 0
            uid = 0
            with open(f"{pdir}/status") as f:
                for ln in f:
                    if ln.startswith("VmRSS:"):
                        rss_kb = int(ln.split()[1])
                    elif ln.startswith("Uid:"):
                        uid = int(ln.split()[1])
            try:
                user = pwd.getpwuid(uid).pw_name
            except Exception:
                user = str(uid)

            cmdline = ""
            try:
                with open(f"{pdir}/cmdline", "rb") as f:
                    cmdline = f.read().replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            if not cmdline:
                cmdline = f"[{comm}]"

            h = int(elapsed_s // 3600)
            m = int((elapsed_s % 3600) // 60)
            s = int(elapsed_s % 60)
            etime = f"{h:02d}:{m:02d}:{s:02d}"

            procs.append({
                "pid": pid,
                "ppid": ppid_val,
                "pgid": pgid_val,
                "user": user,
                "stat": state,
                "cpu_percent": cpu_pct,
                "mem_percent": round(100.0 * rss_kb / mem_total_kb, 1),
                "rss_mb": round(rss_kb / 1024.0, 1),
                "gpu_mem_mb": gpu_map.get(pid, 0),
                "gpu_util_percent": gpu_util_map.get(pid, 0),
                "elapsed": etime,
                "command": cmdline[:260],
            })
        except Exception:
            continue

procs.sort(key=lambda x: (1 if (x["gpu_mem_mb"] > 0 or x["gpu_util_percent"] > 0) else 0, x["gpu_util_percent"], x["gpu_mem_mb"], x["cpu_percent"], x["rss_mb"]), reverse=True)
print(json.dumps(procs[:LIMIT_PLACEHOLDER]))
""".replace("LIMIT_PLACEHOLDER", str(max(5, min(int(limit), 100))))

        find_py = self._find_remote_python_expr(server)
        sh_fallback = (
            "ps -eo pid,user,stat,pcpu,pmem,rss,etime,args --no-headers 2>/dev/null | "
            "sort -k4 -nr | head -n 25 | awk 'BEGIN{printf \"[\"} "
            "{cmd=\"\"; for(i=8;i<=NF;i++) cmd=cmd (i>8?\" \":\"\") $i; gsub(/\\\\/,\"\\\\\\\\\",cmd); gsub(/\"/,\"\\\\\\\"\",cmd); "
            "if(n++>0) printf \",\"; "
            "printf \"{\\\"pid\\\":%d,\\\"user\\\":\\\"%s\\\",\\\"stat\\\":\\\"%s\\\",\\\"cpu_percent\\\":%.1f,\\\"mem_percent\\\":%.1f,\\\"rss_mb\\\":%.1f,\\\"gpu_mem_mb\\\":0,\\\"gpu_util_percent\\\":0,\\\"elapsed\\\":\\\"%s\\\",\\\"command\\\":\\\"%s\\\"}\", $1,$2,$3,$4+0,$5+0,($6+0)/1024.0,$7,substr(cmd,1,220)} "
            "END{printf \"]\\n\"}'"
        )
        cmd = (
            f"{find_py}; "
            f"if [ -n \"$PY_BIN\" ]; then \"$PY_BIN\" -c {shlex.quote(probe)}; "
            f"else sh -c {shlex.quote(sh_fallback)}; fi"
        )
        code, out, err = self.exec_command(server, cmd, timeout=15)
        if code != 0 or not out.strip():
            raise RuntimeError(f"获取进程列表失败: {err.strip() or out.strip()}")
        return json.loads(out.strip().splitlines()[-1])

    def discover_cuda_python(self, server: Dict[str, Any]) -> Dict[str, Any]:
        """Scan common system/conda/venv paths on the worker for a Python with CUDA PyTorch."""
        script = r"""
import glob, json, os, shutil, subprocess

has_gpu = bool(shutil.which("nvidia-smi"))
candidates = []
for p in [
    shutil.which("python3"),
    shutil.which("python"),
    os.path.join(os.environ.get("CONDA_PREFIX", ""), "bin", "python") if os.environ.get("CONDA_PREFIX") else "",
    "/opt/conda/bin/python",
    "/opt/conda/bin/python3",
    "/usr/local/bin/python3",
    os.path.expanduser("~/miniconda3/bin/python"),
    os.path.expanduser("~/anaconda3/bin/python"),
    os.path.expanduser("~/miniforge3/bin/python"),
    os.path.expanduser("~/mambaforge/bin/python"),
    os.path.expanduser("~/clusterpilot_tasks/_occupier/.venv/bin/python"),
]:
    if p and os.path.isfile(p) and p not in candidates:
        candidates.append(p)

for pattern in [
    "/opt/conda/envs/*/bin/python",
    os.path.expanduser("~/miniconda3/envs/*/bin/python"),
    os.path.expanduser("~/anaconda3/envs/*/bin/python"),
    os.path.expanduser("~/miniforge3/envs/*/bin/python"),
    os.path.expanduser("~/mambaforge/envs/*/bin/python"),
    os.path.expanduser("~/.conda/envs/*/bin/python"),
    "/root/miniconda3/envs/*/bin/python",
    "/root/anaconda3/envs/*/bin/python",
]:
    for p in sorted(glob.glob(pattern)):
        if os.path.isfile(p) and p not in candidates:
            candidates.append(p)

# Also ask conda directly if available in shell
try:
    rc = subprocess.run("bash -lc 'conda env list 2>/dev/null'", shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=6)
    for ln in rc.stdout.splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        env_dir = ln.split()[-1]
        py = os.path.join(env_dir, "bin", "python")
        if os.path.isfile(py) and py not in candidates:
            candidates.append(py)
except Exception:
    pass

found_cuda_py = ""
for py in candidates:
    try:
        r = subprocess.run(
            [py, "-c", "import torch; print('OK' if torch.cuda.is_available() else 'NO')"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=8
        )
        if r.returncode == 0 and "OK" in r.stdout:
            found_cuda_py = py
            break
    except Exception:
        pass

print(json.dumps({
    "has_gpu": has_gpu,
    "cuda_python": found_cuda_py,
    "default_python": shutil.which("python3") or "python3",
    "checked_count": len(candidates),
}))
"""
        code, out, err = self.exec_command(server, f"python3 -c {shlex.quote(script)}", timeout=30)
        if code != 0 or not out.strip():
            return {"has_gpu": False, "cuda_python": "", "default_python": "python3", "error": err.strip()}
        return json.loads(out.strip().splitlines()[-1])

    def kill_remote_process(self, server: Dict[str, Any], pid: int, force: bool = False) -> Tuple[bool, str]:
        sig = "KILL" if force else "TERM"
        cmd = f"kill -{sig} {int(pid)}"
        code, _, err = self.exec_command(server, cmd, timeout=10)
        if code != 0:
            return False, f"终止进程 {pid} 失败: {err.strip() or '权限不足或进程不存在'}"
        return True, f"已向进程 {pid} 发送 SIG{sig}"


ssh_manager = SSHManager()
