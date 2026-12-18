from __future__ import annotations

"""
Built-in Google Colab integration (Apache-2.0 compatible protocol based on google-colab-cli).
Supports:
- Multi-account OAuth2 authorization (auth URL + localhost callback code exchange + auto token refresh)
- Account Compute Units (CCU) balance & hourly consumption rate (`GET /tun/m/ccu-info`)
- Runtime provisioning (`assign`), listing (`assignments`), proxy token refresh, and teardown (`unassign`)
- Pure-Python RFC 6455 WebSocket-to-socketpair bridge for Paramiko SSH over `/colab/ssh`
  (works through optional HTTP/SOCKS5 proxies with zero extra pip dependencies).
"""

import base64
import hashlib
import html as _html
import json
import logging
import os
import re
import secrets
import socket
import ssl
import struct
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from app.ssh_manager import _open_proxy_socket, generate_ed25519_keypair, load_private_key

logger = logging.getLogger("clusterpilot.colab")

# Public OAuth2 client from googlecolab/google-colab-cli (Apache-2.0)
COLAB_OAUTH_CLIENT_ID = "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
COLAB_OAUTH_CLIENT_SECRET = "d-FL95Q19q7MQmFpd7hHD0Ty"
COLAB_OAUTH_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
COLAB_OAUTH_TOKEN_URI = "https://oauth2.googleapis.com/token"
# Official Google Cloud SDK remote landing page registered to this OAuth client:
# displays the authorization code directly on Google's page with a copy button (no localhost needed!).
COLAB_OAUTH_REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"
COLAB_OAUTH_SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]

COLAB_DOMAIN = "https://colab.research.google.com"
COLAB_USER_INFO_URL = "https://colab.pa.googleapis.com/v1/user-info"
TUN_PREFIX = "/tun/m"
HIGH_MEM_ACCELERATORS = {"NONE", "T4", "A100"}
TPU_ACCELERATORS = {"V28", "V5E1", "V6E1"}
VALID_ACCELERATORS = ("NONE", "T4", "L4", "G4", "A100", "H100", "V5E1", "V6E1")
DEFAULT_GPU_TIERS = ("H100", "A100", "L4", "G4", "T4")
DEFAULT_TPU_TIERS = ("V6E1", "V5E1")
_GPU_PRIORITY_RANK: Dict[str, int] = {
    "B200": 110,
    "H200": 100,
    "H100": 90,
    "A100": 80,
    "L40S": 72,
    "L40": 70,
    "L4": 60,
    "G4": 50,
    "V100": 40,
    "T4": 30,
    "P100": 20,
    "K80": 10,
}
_ACCEL_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,31}$")


def is_tpu_accelerator(code: str, eligible_tpus: Optional[List[str]] = None) -> bool:
    acc = (code or "").upper().strip()
    if not acc:
        return False
    if acc in TPU_ACCELERATORS:
        return True
    if eligible_tpus and acc in {str(x).upper().strip() for x in eligible_tpus}:
        return True
    return bool(re.fullmatch(r"V[0-9][A-Z0-9-]*", acc))


def sort_gpu_tiers(gpus: List[str]) -> List[str]:
    seen = set()
    cleaned: List[str] = []
    for g in gpus:
        code = str(g or "").upper().strip()
        if not code or code == "NONE" or not _ACCEL_CODE_RE.match(code):
            continue
        if code not in seen:
            seen.add(code)
            cleaned.append(code)
    # Unknown brand-new GPUs (e.g. future Google releases) default to rank 85 so AUTO tries them early
    cleaned.sort(key=lambda c: (-_GPU_PRIORITY_RANK.get(c, 85), c))
    return cleaned


def parse_eligible_accelerators(payload: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """Extract (eligible_gpus, eligible_tpus) from Colab /tun/m/ccu-info or /v1/user-info payloads."""
    gpus: List[str] = []
    tpus: List[str] = []
    if not isinstance(payload, dict):
        return gpus, tpus

    raw_gpus = payload.get("eligibleGpus") or payload.get("eligible_gpus")
    if isinstance(raw_gpus, list):
        for item in raw_gpus:
            if isinstance(item, str) and item.strip():
                gpus.append(item.upper().strip())

    raw_tpus = payload.get("eligibleTpus") or payload.get("eligible_tpus")
    if isinstance(raw_tpus, list):
        for item in raw_tpus:
            if isinstance(item, str) and item.strip():
                tpus.append(item.upper().strip())

    raw_accels = payload.get("eligibleAccelerators") or payload.get("eligible_accelerators")
    if isinstance(raw_accels, list):
        for entry in raw_accels:
            if not isinstance(entry, dict):
                continue
            variant = str(entry.get("variant") or "").upper()
            models = entry.get("models") or []
            if not isinstance(models, list):
                continue
            for m in models:
                code = str(m or "").upper().strip()
                if not code or code == "NONE" or not _ACCEL_CODE_RE.match(code):
                    continue
                if "TPU" in variant or is_tpu_accelerator(code):
                    if code not in tpus:
                        tpus.append(code)
                else:
                    if code not in gpus:
                        gpus.append(code)

    sorted_gpus = sort_gpu_tiers(gpus)
    seen_tpu = set()
    sorted_tpus: List[str] = []
    for t in tpus:
        code = str(t or "").upper().strip()
        if code and code != "NONE" and _ACCEL_CODE_RE.match(code) and code not in seen_tpu:
            seen_tpu.add(code)
            sorted_tpus.append(code)
    sorted_tpus.sort(reverse=True)
    return sorted_gpus, sorted_tpus


def _build_httpx_proxy(proxy_url: str = "", proxy_username: str = "", proxy_password: str = "") -> Optional[str]:
    url = (proxy_url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    if proxy_username and "@" not in url.split("://", 1)[1]:
        scheme, rest = url.split("://", 1)
        from urllib.parse import quote
        cred = quote(proxy_username, safe="")
        if proxy_password:
            cred += ":" + quote(proxy_password, safe="")
        url = f"{scheme}://{cred}@{rest}"
    return url


def _http_client(
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
    timeout: float = 30.0,
) -> httpx.Client:
    px = _build_httpx_proxy(proxy_url, proxy_username, proxy_password)
    kwargs: Dict[str, Any] = {"timeout": timeout, "follow_redirects": True}
    if px:
        kwargs["proxy"] = px
    return httpx.Client(**kwargs)


def _strip_xssi(text: str) -> str:
    s = (text or "").lstrip()
    if s.startswith(")]}'"):
        nl = s.find("\n")
        return s[nl + 1 :] if nl != -1 else ""
    return s


def _uuid_to_nbh(u: Optional[uuid.UUID] = None) -> str:
    s = str(u or uuid.uuid4()).replace("-", "_")
    return s + "." * max(0, 44 - len(s))


def build_oauth_authorize_url(state_token: str = "") -> Dict[str, str]:
    """Build Google OAuth2 authorization URL with PKCE (required by Google's remote landing page)."""
    st = state_token or secrets.token_urlsafe(16)
    code_verifier = secrets.token_urlsafe(64)
    code_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(code_verifier.encode("ascii")).digest()
    ).decode("ascii").rstrip("=")
    params = {
        "client_id": COLAB_OAUTH_CLIENT_ID,
        "redirect_uri": COLAB_OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(COLAB_OAUTH_SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "token_usage": "remote",
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "state": st,
    }
    return {
        "auth_url": f"{COLAB_OAUTH_AUTH_URI}?{urlencode(params)}",
        "state": st,
        "code_verifier": code_verifier,
        "redirect_uri": COLAB_OAUTH_REDIRECT_URI,
    }


def extract_oauth_code(code_or_url: str) -> str:
    """Accept either a raw authorization code or the full http://localhost/?code=... callback URL."""
    raw = (code_or_url or "").strip()
    if not raw:
        raise ValueError("请输入授权码或回调 URL")
    if raw.startswith("http://") or raw.startswith("https://") or "code=" in raw:
        parsed = urlparse(raw if "://" in raw else f"http://localhost/?{raw.lstrip('?')}")
        qs = parse_qs(parsed.query)
        if qs.get("error"):
            raise ValueError(f"Google 授权失败: {qs['error'][0]}")
        codes = qs.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
        raise ValueError("回调 URL 中未找到 code 参数，请复制完整地址栏链接")
    return raw


def exchange_oauth_code(
    code_or_url: str,
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
    code_verifier: str = "",
) -> Dict[str, Any]:
    """Exchange OAuth2 authorization code (with PKCE code_verifier) for tokens and Google email."""
    raw = (code_or_url or "").strip()
    redirect_uri = COLAB_OAUTH_REDIRECT_URI
    if raw.startswith("http://localhost"):
        parsed = urlparse(raw)
        redirect_uri = f"{parsed.scheme}://{parsed.netloc}"
    code = extract_oauth_code(raw)
    form_data: Dict[str, str] = {
        "code": code,
        "client_id": COLAB_OAUTH_CLIENT_ID,
        "client_secret": COLAB_OAUTH_CLIENT_SECRET,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    if code_verifier:
        form_data["code_verifier"] = code_verifier
    with _http_client(proxy_url, proxy_username, proxy_password, timeout=25.0) as client:
        resp = client.post(COLAB_OAUTH_TOKEN_URI, data=form_data)
        if resp.status_code >= 400:
            raise RuntimeError(f"换取 Google Token 失败 (HTTP {resp.status_code}): {resp.text[:300]}")
        tok = resp.json()
        access_token = tok.get("access_token") or ""
        refresh_token = tok.get("refresh_token") or ""
        expires_in = int(tok.get("expires_in") or 3600)
        if not access_token:
            raise RuntimeError("Google 未返回 access_token")

        email = ""
        display_name = ""
        try:
            ui = client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if ui.status_code == 200:
                uinfo = ui.json()
                email = str(uinfo.get("email") or "").strip()
                display_name = str(uinfo.get("name") or email).strip()
        except Exception:
            pass

    return {
        "email": email or f"colab-{secrets.token_hex(4)}",
        "display_name": display_name or email,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_expires_at": time.time() + max(60, expires_in - 60),
    }


def refresh_oauth_token(
    refresh_token: str,
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
) -> Tuple[str, float]:
    """Refresh an expired Google OAuth2 access token using refresh_token."""
    if not refresh_token:
        raise RuntimeError("该 Google 账号缺少 refresh_token，请重新授权")
    with _http_client(proxy_url, proxy_username, proxy_password, timeout=20.0) as client:
        resp = client.post(
            COLAB_OAUTH_TOKEN_URI,
            data={
                "refresh_token": refresh_token,
                "client_id": COLAB_OAUTH_CLIENT_ID,
                "client_secret": COLAB_OAUTH_CLIENT_SECRET,
                "grant_type": "refresh_token",
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"刷新 Google Token 失败 (HTTP {resp.status_code}): {resp.text[:240]}")
        tok = resp.json()
        access_token = tok.get("access_token") or ""
        expires_in = int(tok.get("expires_in") or 3600)
        if not access_token:
            raise RuntimeError("刷新 Token 未返回 access_token")
        return access_token, time.time() + max(60, expires_in - 60)


def ensure_valid_access_token(account: Dict[str, Any], persist_cb=None) -> str:
    """Return a valid access_token for a colab_account dict, refreshing if expired."""
    now = time.time()
    token = account.get("access_token") or ""
    exp = float(account.get("token_expires_at") or 0)
    if token and exp > now + 45:
        return token
    new_tok, new_exp = refresh_oauth_token(
        account.get("refresh_token") or "",
        proxy_url=account.get("proxy_url") or "",
        proxy_username=account.get("proxy_username") or "",
        proxy_password=account.get("proxy_password") or "",
    )
    account["access_token"] = new_tok
    account["token_expires_at"] = new_exp
    if persist_cb:
        persist_cb(int(account["id"]), new_tok, new_exp)
    return new_tok


def _summarize_http_error(resp: httpx.Response) -> str:
    """Extract a concise, human-readable 1-line summary from Google JSON or HTML error responses."""
    raw = (resp.text or "").strip()
    if not raw:
        return resp.reason_phrase or f"HTTP {resp.status_code}"
    # 1. Try JSON (strip XSSI prefix first)
    cleaned = _strip_xssi(raw).strip()
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
            err_obj = obj.get("error")
            if isinstance(err_obj, dict) and err_obj.get("message"):
                return str(err_obj["message"]).strip()[:200]
            if isinstance(err_obj, str) and err_obj.strip():
                return err_obj.strip()[:200]
            for k in ("message", "detail", "error_description"):
                if obj.get(k):
                    return str(obj[k]).strip()[:200]
        except Exception:
            pass
    # 2. If HTML error page (e.g. Google 400/403/502 page), extract <title> + plain text without tags
    if "<html" in raw.lower() or "<!doctype" in raw.lower() or "<title" in raw.lower():
        m_title = re.search(r"<title[^>]*>(.*?)</title>", raw, flags=re.IGNORECASE | re.DOTALL)
        title = _html.unescape(re.sub(r"\s+", " ", m_title.group(1)).strip()) if m_title else ""
        # Remove style/script blocks then strip tags
        no_sc = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw, flags=re.IGNORECASE | re.DOTALL)
        plain = _html.unescape(re.sub(r"<[^>]+>", " ", no_sc))
        plain = re.sub(r"\s+", " ", plain).strip()
        if title and title.lower() not in plain.lower():
            summary = f"{title}: {plain}"
        else:
            summary = title or plain
        return (summary or f"HTTP {resp.status_code}")[:180]
    return re.sub(r"\s+", " ", cleaned)[:200]


def _colab_request(
    account: Dict[str, Any],
    path: str,
    method: str = "GET",
    params: Optional[Dict[str, str]] = None,
    extra_headers: Optional[Dict[str, str]] = None,
    timeout: float = 45.0,
    persist_cb=None,
) -> Dict[str, Any]:
    token = ensure_valid_access_token(account, persist_cb=persist_cb)
    url = f"{COLAB_DOMAIN}{path}"
    q = dict(params or {})
    q["authuser"] = "0"
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "X-Colab-Client-Agent": "colab-cli",
    }
    if extra_headers:
        headers.update(extra_headers)

    with _http_client(
        account.get("proxy_url") or "",
        account.get("proxy_username") or "",
        account.get("proxy_password") or "",
        timeout=timeout,
    ) as client:
        kwargs: Dict[str, Any] = {"params": q, "headers": headers}
        if method.upper() == "POST":
            kwargs["content"] = b"{}"
        resp = client.request(method.upper(), url, **kwargs)
        if resp.status_code >= 400:
            summary = _summarize_http_error(resp)
            raise RuntimeError(f"Colab API {method} {path} 失败 (HTTP {resp.status_code}): {summary}")
        body = _strip_xssi(resp.text).strip()
        if not body:
            return {}
        try:
            return json.loads(body)
        except Exception:
            return {"raw": body}


def fetch_account_user_info(account: Dict[str, Any], persist_cb=None) -> Dict[str, Any]:
    """Best-effort query GET https://colab.pa.googleapis.com/v1/user-info for eligibleAccelerators."""
    token = ensure_valid_access_token(account, persist_cb=persist_cb)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "X-Colab-Client-Agent": "colab-cli",
    }
    with _http_client(
        account.get("proxy_url") or "",
        account.get("proxy_username") or "",
        account.get("proxy_password") or "",
        timeout=12.0,
    ) as client:
        resp = client.get(COLAB_USER_INFO_URL, headers=headers)
        if resp.status_code >= 400:
            return {}
        body = _strip_xssi(resp.text).strip()
        if not body:
            return {}
        try:
            obj = json.loads(body)
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}


def fetch_account_ccu(account: Dict[str, Any], persist_cb=None) -> Dict[str, Any]:
    """Query GET /tun/m/ccu-info (+ best-effort /v1/user-info) for Compute Units and eligible accelerators."""
    data = _colab_request(account, f"{TUN_PREFIX}/ccu-info", method="GET", timeout=20.0, persist_cb=persist_cb)
    gpus, tpus = parse_eligible_accelerators(data)
    if not gpus or not tpus:
        try:
            uinfo = fetch_account_user_info(account, persist_cb=persist_cb)
            u_gpus, u_tpus = parse_eligible_accelerators(uinfo)
            if u_gpus:
                gpus = sort_gpu_tiers(gpus + u_gpus)
            if u_tpus:
                for t in u_tpus:
                    if t not in tpus:
                        tpus.append(t)
                tpus.sort(reverse=True)
        except Exception:
            pass
    result: Dict[str, Any] = {
        "current_balance": float(data.get("currentBalance") or 0.0),
        "consumption_rate_hourly": float(data.get("consumptionRateHourly") or 0.0),
        "assignments_count": int(data.get("assignmentsCount") or 0),
    }
    if gpus:
        result["eligible_gpus"] = gpus
    if tpus:
        result["eligible_tpus"] = tpus
    return result


def list_account_assignments(account: Dict[str, Any], persist_cb=None) -> List[Dict[str, Any]]:
    data = _colab_request(account, f"{TUN_PREFIX}/assignments", method="GET", timeout=20.0, persist_cb=persist_cb)
    items = data.get("assignments") or []
    return items if isinstance(items, list) else []


def assign_colab_runtime(
    account: Dict[str, Any],
    accelerator: str = "T4",
    high_mem: bool = False,
    persist_cb=None,
) -> Dict[str, Any]:
    """Allocate a new Colab runtime and return endpoint + proxy info."""
    acc = (accelerator or "T4").upper().strip()
    if not _ACCEL_CODE_RE.match(acc):
        raise ValueError(f"无效的 Colab 加速器类型: {acc}")
    is_tpu = is_tpu_accelerator(acc, account.get("eligible_tpus"))
    params: Dict[str, str] = {"nbh": _uuid_to_nbh()}
    if acc == "NONE":
        params["variant"] = "DEFAULT"
    elif is_tpu:
        params["variant"] = "TPU"
        params["accelerator"] = acc
    else:
        params["variant"] = "GPU"
        params["accelerator"] = acc
    allow_hm = acc in HIGH_MEM_ACCELERATORS or (not is_tpu and acc not in VALID_ACCELERATORS)
    if high_mem and allow_hm:
        params["shape"] = "hm"

    try:
        first = _colab_request(account, f"{TUN_PREFIX}/assign", method="GET", params=params, timeout=45.0, persist_cb=persist_cb)
    except RuntimeError as exc:
        if "HTTP 400" in str(exc):
            raise RuntimeError(f"Colab 拒绝分配 {acc}（HTTP 400）：该规格当前账号可能无权限、暂不可用或不支持所选内存规格") from exc
        raise
    if first.get("endpoint") and first.get("runtimeProxyInfo"):
        res = first
    else:
        xsrf = first.get("token") or ""
        if not xsrf:
            raise RuntimeError(f"Colab 未返回分配令牌: {first}")
        res = _colab_request(
            account,
            f"{TUN_PREFIX}/assign",
            method="POST",
            params=params,
            extra_headers={"X-Goog-Colab-Token": xsrf},
            timeout=90.0,
            persist_cb=persist_cb,
        )

    endpoint = str(res.get("endpoint") or "").strip()
    proxy_info = res.get("runtimeProxyInfo") or {}
    proxy_url = str(proxy_info.get("url") or "").strip()
    proxy_token = str(proxy_info.get("token") or "").strip()
    exp_in = int(proxy_info.get("tokenExpiresInSeconds") or 3600)
    if not endpoint or not proxy_url or not proxy_token:
        raise RuntimeError(f"Colab 分配响应缺少连接信息: {res}")
    return {
        "endpoint": endpoint,
        "proxy_url": proxy_url,
        "proxy_token": proxy_token,
        "proxy_token_expires_at": time.time() + max(60, exp_in - 60),
        "accelerator": acc,
        "high_mem": bool(high_mem and allow_hm),
    }


def unassign_colab_runtime(account: Dict[str, Any], endpoint: str, persist_cb=None) -> None:
    """Stop and release a Colab runtime VM."""
    ep = (endpoint or "").strip()
    if not ep:
        return
    path = f"{TUN_PREFIX}/unassign/{ep}"
    first = _colab_request(account, path, method="GET", timeout=20.0, persist_cb=persist_cb)
    xsrf = first.get("token") or ""
    if xsrf:
        _colab_request(
            account,
            path,
            method="POST",
            extra_headers={"X-Goog-Colab-Token": xsrf},
            timeout=25.0,
            persist_cb=persist_cb,
        )


def refresh_runtime_proxy_info(account: Dict[str, Any], endpoint: str, persist_cb=None) -> Optional[Dict[str, Any]]:
    """Fetch fresh runtimeProxyInfo (url + token) for an active Colab endpoint."""
    for item in list_account_assignments(account, persist_cb=persist_cb):
        if item.get("endpoint") == endpoint:
            pi = item.get("runtimeProxyInfo") or {}
            if pi.get("url") and pi.get("token"):
                exp_in = int(pi.get("tokenExpiresInSeconds") or 3600)
                return {
                    "proxy_url": str(pi["url"]),
                    "proxy_token": str(pi["token"]),
                    "proxy_token_expires_at": time.time() + max(60, exp_in - 60),
                }
    return None


# ---------------- Pure-Python RFC 6455 WebSocket-to-Socketpair Bridge ----------------

def _ws_send_frame(sock: socket.socket, opcode: int, payload: bytes) -> None:
    mask_key = os.urandom(4)
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", n))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", n))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    return bytes(buf)


def _ws_recv_frame(sock: socket.socket) -> Tuple[int, bytes]:
    b1, b2 = _recv_exact(sock, 2)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(sock, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(sock, 8))[0]
    mask_key = _recv_exact(sock, 4) if masked else b""
    payload = _recv_exact(sock, length) if length else b""
    if masked:
        payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return opcode, payload


def open_colab_ssh_socket(
    runtime_url: str,
    runtime_token: str,
    ed25519_pubkey: str,
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
    timeout: float = 15.0,
) -> socket.socket:
    """
    Open a WSS connection to Colab's `/colab/ssh` endpoint and bridge it to a local
    socketpair so Paramiko can connect directly over `sock=` without any external CLI.
    """
    parsed = urlparse(runtime_url)
    host = parsed.hostname
    if not host:
        raise RuntimeError(f"无效的 Colab Runtime URL: {runtime_url}")
    port = parsed.port or (443 if parsed.scheme in ("https", "wss") else 80)
    use_tls = parsed.scheme in ("https", "wss")

    if proxy_url:
        raw_sock = _open_proxy_socket(
            proxy_url,
            host,
            port,
            timeout=timeout,
            proxy_username=proxy_username,
            proxy_password=proxy_password,
        )
    else:
        raw_sock = socket.create_connection((host, port), timeout=timeout)

    ws_sock: socket.socket = raw_sock
    try:
        if use_tls:
            ctx = ssl.create_default_context()
            ws_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        ws_sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        qs = urlencode(
            [
                ("colab-runtime-proxy-token", runtime_token),
                ("colab-client-agent", "colab-cli"),
                ("colab-client-agent", "ssh-mode-proxy"),
            ]
        )
        req_lines = [
            f"GET /colab/ssh?{qs} HTTP/1.1",
            f"Host: {host}:{port}" if parsed.port else f"Host: {host}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
            f"X-Colab-Ssh-Pubkey: {ed25519_pubkey.strip()}",
            "X-Colab-Client-Agent: colab-cli",
        ]
        # Note: intentionally NO Origin header (Colab rejects Origin with HTTP 403)
        ws_sock.sendall(("\r\n".join(req_lines) + "\r\n\r\n").encode("utf-8"))

        resp_buf = bytearray()
        while b"\r\n\r\n" not in resp_buf and len(resp_buf) < 16384:
            ch = ws_sock.recv(1024)
            if not ch:
                break
            resp_buf.extend(ch)
        head_end = resp_buf.find(b"\r\n\r\n")
        head_text = bytes(resp_buf[:head_end]).decode("latin1", errors="replace") if head_end != -1 else ""
        status_line = head_text.split("\r\n", 1)[0]
        if " 101 " not in status_line:
            raise RuntimeError(f"Colab SSH WebSocket 握手失败: {status_line or '无响应'}")
        ws_sock.settimeout(None)
    except Exception:
        try:
            ws_sock.close()
        except Exception:
            pass
        raise

    local_end, bridge_end = socket.socketpair()
    stop_flag = threading.Event()
    send_lock = threading.Lock()

    def _ws_to_local():
        try:
            while not stop_flag.is_set():
                opcode, payload = _ws_recv_frame(ws_sock)
                if opcode in (1, 2, 0):
                    if payload:
                        bridge_end.sendall(payload)
                elif opcode == 8:  # close
                    break
                elif opcode == 9:  # ping -> pong
                    with send_lock:
                        _ws_send_frame(ws_sock, 10, payload)
        except Exception:
            pass
        finally:
            stop_flag.set()
            for s in (bridge_end, ws_sock):
                try:
                    s.close()
                except Exception:
                    pass

    def _local_to_ws():
        try:
            while not stop_flag.is_set():
                data = bridge_end.recv(16384)
                if not data:
                    break
                with send_lock:
                    _ws_send_frame(ws_sock, 2, data)
        except Exception:
            pass
        finally:
            stop_flag.set()
            try:
                with send_lock:
                    _ws_send_frame(ws_sock, 8, b"")
            except Exception:
                pass
            for s in (bridge_end, ws_sock):
                try:
                    s.close()
                except Exception:
                    pass

    threading.Thread(target=_ws_to_local, daemon=True).start()
    threading.Thread(target=_local_to_ws, daemon=True).start()
    return local_end


def pubkey_from_private_pem(private_key_pem: str, passphrase: str = "") -> str:
    """Derive `ssh-ed25519 <base64>` public key string from a stored private key."""
    pkey = load_private_key(private_key_pem, passphrase)
    return f"{pkey.get_name()} {pkey.get_base64()}"
