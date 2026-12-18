from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urlparse

import httpx
from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

from app import database as db

logger = logging.getLogger("clusterpilot.llm")

LLM_PROVIDERS: List[Dict[str, Any]] = [
    {
        "id": "openai",
        "name": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "api_format": "openai",
        "default_model": "gpt-4o-mini",
        "suggest_proxy": True,
        "key_placeholder": "sk-...",
    },
    {
        "id": "anthropic",
        "name": "Anthropic",
        "base_url": "https://api.anthropic.com",
        "api_format": "anthropic",
        "default_model": "claude-sonnet-4-20250514",
        "suggest_proxy": True,
        "key_placeholder": "sk-ant-...",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base_url": "https://api.deepseek.com/v1",
        "api_format": "openai",
        "default_model": "deepseek-chat",
        "suggest_proxy": False,
        "key_placeholder": "sk-...",
    },
    {
        "id": "gemini",
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "api_format": "openai",
        "default_model": "gemini-2.5-flash",
        "suggest_proxy": True,
        "key_placeholder": "AIza...",
    },
    {
        "id": "openrouter",
        "name": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "api_format": "openai",
        "default_model": "openai/gpt-4o-mini",
        "suggest_proxy": True,
        "key_placeholder": "sk-or-...",
    },
    {
        "id": "xai",
        "name": "xAI / Grok",
        "base_url": "https://api.x.ai/v1",
        "api_format": "openai",
        "default_model": "grok-3-mini",
        "suggest_proxy": True,
        "key_placeholder": "xai-...",
    },
    {
        "id": "qwen",
        "name": "阿里云百炼 / Qwen",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "api_format": "openai",
        "default_model": "qwen-plus",
        "suggest_proxy": False,
        "key_placeholder": "sk-...",
    },
    {
        "id": "zhipu",
        "name": "智谱 AI / GLM",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "api_format": "openai",
        "default_model": "glm-4-flash",
        "suggest_proxy": False,
        "key_placeholder": "输入智谱 API Key",
    },
    {
        "id": "moonshot",
        "name": "Moonshot / Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "api_format": "openai",
        "default_model": "moonshot-v1-8k",
        "suggest_proxy": False,
        "key_placeholder": "sk-...",
    },
    {
        "id": "siliconflow",
        "name": "硅基流动 / SiliconFlow",
        "base_url": "https://api.siliconflow.cn/v1",
        "api_format": "openai",
        "default_model": "Qwen/Qwen2.5-7B-Instruct",
        "suggest_proxy": False,
        "key_placeholder": "sk-...",
    },
    {
        "id": "groq",
        "name": "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "api_format": "openai",
        "default_model": "llama-3.3-70b-versatile",
        "suggest_proxy": True,
        "key_placeholder": "gsk_...",
    },
    {
        "id": "custom",
        "name": "自定义厂商",
        "base_url": "",
        "api_format": "openai",
        "default_model": "",
        "suggest_proxy": False,
        "key_placeholder": "输入上游 API Key",
    },
]

_PROVIDERS_BY_ID: Dict[str, Dict[str, Any]] = {p["id"]: p for p in LLM_PROVIDERS}

_HOP_BY_HOP_HEADERS = {
    "host",
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "accept-encoding",
}

_RESPONSE_SKIP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
}

_VERSION_SUFFIX_RE = re.compile(r"/v\d+[a-z0-9_-]*$", re.IGNORECASE)


def list_llm_providers() -> List[Dict[str, Any]]:
    return [dict(p) for p in LLM_PROVIDERS]


def get_llm_provider(provider_id: str) -> Optional[Dict[str, Any]]:
    p = _PROVIDERS_BY_ID.get((provider_id or "").strip().lower())
    return dict(p) if p else None


def mask_api_key(raw_key: str) -> str:
    s = (raw_key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:6]}...{s[-4:]}"


def normalize_base_url(url: str) -> str:
    cleaned = (url or "").strip().rstrip("/")
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("厂商接口地址必须是以 http:// 或 https:// 开头的有效 URL")
    return cleaned


def resolve_provider_defaults(
    provider: str,
    base_url: str = "",
    api_format: Optional[str] = None,
    default_model: str = "",
) -> Dict[str, str]:
    pid = (provider or "custom").strip().lower()
    preset = get_llm_provider(pid)
    resolved_base = (base_url or "").strip()
    if not resolved_base and preset:
        resolved_base = preset["base_url"]
    resolved_base = normalize_base_url(resolved_base)
    if not resolved_base:
        raise ValueError("自定义厂商必须填写接口地址 Base URL")

    resolved_format = (api_format or "").strip().lower()
    if resolved_format not in ("openai", "anthropic", "gemini", "custom"):
        resolved_format = preset["api_format"] if preset else "openai"

    resolved_model = (default_model or "").strip()
    if not resolved_model and preset:
        resolved_model = preset.get("default_model", "")

    return {
        "provider": pid if preset else "custom",
        "base_url": resolved_base,
        "api_format": resolved_format,
        "default_model": resolved_model,
    }


def build_httpx_proxy_url(
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
) -> Optional[str]:
    url = (proxy_url or "").strip()
    if not url:
        return None
    if "://" not in url:
        url = "http://" + url
    if proxy_username and "@" not in url.split("://", 1)[1]:
        scheme, rest = url.split("://", 1)
        cred = quote(proxy_username, safe="")
        if proxy_password:
            cred += ":" + quote(proxy_password, safe="")
        url = f"{scheme}://{cred}@{rest}"
    return url


def build_upstream_url(base_url: str, subpath: str, api_format: str = "openai") -> str:
    base = (base_url or "").strip().rstrip("/")
    path = (subpath or "").strip().lstrip("/")
    if not path:
        return base

    # Avoid duplicating /v1 when client calls /llm/v1/... and base_url already ends with /v1, /v4, /openai, etc.
    if path.startswith("v1/"):
        base_lower = base.lower()
        if (
            base_lower.endswith("/v1")
            or (api_format == "openai" and (_VERSION_SUFFIX_RE.search(base_lower) or base_lower.endswith("/openai")))
        ):
            path = path[3:]
    elif path == "v1":
        base_lower = base.lower()
        if base_lower.endswith("/v1") or (api_format == "openai" and _VERSION_SUFFIX_RE.search(base_lower)):
            path = ""

    return f"{base}/{path}" if path else base


def _extract_relay_token(request: Request) -> tuple[str, bool]:
    """Return (relay_token, came_from_query_key)."""
    auth = request.headers.get("authorization") or ""
    if auth:
        parts = auth.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            tok = parts[1].strip()
            if tok:
                return tok, False
        elif auth.strip():
            return auth.strip(), False

    for hdr in ("x-api-key", "x-goog-api-key"):
        val = (request.headers.get(hdr) or "").strip()
        if val:
            return val, False

    q_key = (request.query_params.get("key") or "").strip()
    if q_key:
        return q_key, True

    return "", False


def _inject_upstream_auth(
    headers: Dict[str, str],
    api_key: str,
    api_format: str,
) -> None:
    fmt = (api_format or "openai").lower()
    if fmt == "anthropic":
        headers["x-api-key"] = api_key
        if not any(k.lower() == "anthropic-version" for k in headers):
            headers["anthropic-version"] = "2023-06-01"
    elif fmt == "gemini":
        headers["x-goog-api-key"] = api_key
    else:
        headers["authorization"] = f"Bearer {api_key}"


def _extract_model_ids(body: Any) -> List[str]:
    """Extract normalized model IDs from OpenAI / Anthropic / Gemini / generic /models responses."""
    raw_items: List[Any] = []
    if isinstance(body, dict):
        if isinstance(body.get("data"), list):
            raw_items = body["data"]
        elif isinstance(body.get("models"), list):
            raw_items = body["models"]
    elif isinstance(body, list):
        raw_items = body

    seen = set()
    models: List[str] = []
    for item in raw_items:
        mid = ""
        if isinstance(item, str):
            mid = item.strip()
        elif isinstance(item, dict):
            mid = str(item.get("id") or item.get("name") or item.get("model") or "").strip()
        if mid.startswith("models/"):
            mid = mid[len("models/"):]
        if mid and mid not in seen:
            seen.add(mid)
            models.append(mid)
    return models


def is_models_cache_stale(models_synced_at: Optional[float], ttl_seconds: float = 86400.0) -> bool:
    """Return True if model list was never synced, is older than ttl_seconds, or is from a previous local day."""
    if not models_synced_at:
        return True
    now = time.time()
    if (now - float(models_synced_at)) >= ttl_seconds:
        return True
    synced_day = time.localtime(float(models_synced_at))[:3]
    today = time.localtime(now)[:3]
    return synced_day < today


async def fetch_upstream_models(
    base_url: str,
    api_key: str,
    api_format: str = "openai",
    proxy_url: str = "",
    proxy_username: str = "",
    proxy_password: str = "",
    proxy_name: str = "",
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Fetch available model IDs from the upstream provider using base_url, api_key, and optional proxy."""
    clean_key = (api_key or "").strip()
    clean_base = (base_url or "").strip()
    if not clean_key or not clean_base:
        return {"ok": False, "models": [], "count": 0, "message": "缺少上游接口地址或 API Key"}

    try:
        clean_base = normalize_base_url(clean_base)
    except ValueError as exc:
        return {"ok": False, "models": [], "count": 0, "message": str(exc)}

    fmt = (api_format or "openai").strip().lower()
    probe_path = "v1/models" if fmt == "anthropic" else ("v1beta/models" if fmt == "gemini" else "models")
    target_url = build_upstream_url(clean_base, probe_path, api_format=fmt)

    headers: Dict[str, str] = {"Accept": "application/json"}
    _inject_upstream_auth(headers, clean_key, fmt)

    proxy_str = build_httpx_proxy_url(proxy_url, proxy_username, proxy_password)
    client_kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(timeout),
        "follow_redirects": True,
    }
    if proxy_str:
        client_kwargs["proxy"] = proxy_str

    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(target_url, headers=headers)
        ms = round((time.perf_counter() - t0) * 1000, 1)
        if 200 <= resp.status_code < 300:
            models: List[str] = []
            try:
                models = _extract_model_ids(resp.json())
            except Exception:
                models = []
            via = f"，经代理 {proxy_name}" if proxy_str and proxy_name else ""
            return {
                "ok": True,
                "status_code": resp.status_code,
                "latency_ms": ms,
                "models": models,
                "count": len(models),
                "message": f"获取成功 ({ms} ms，共 {len(models)} 个模型{via})",
            }
        snippet = (resp.text or "").strip().replace("\n", " ")[:220]
        msg = f"上游返回 HTTP {resp.status_code}: {snippet}" if snippet else f"上游返回 HTTP {resp.status_code}"
        return {
            "ok": False,
            "status_code": resp.status_code,
            "latency_ms": ms,
            "models": [],
            "count": 0,
            "message": msg,
        }
    except Exception as exc:
        return {"ok": False, "models": [], "count": 0, "message": f"连接失败: {exc}"}


async def get_or_sync_llm_models(
    key_record: Dict[str, Any],
    force: bool = False,
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Return stored model list for a key, auto-refreshing from upstream when empty, stale (new day / >24h), or forced."""
    cached = list(key_record.get("available_models") or [])
    synced_at = key_record.get("models_synced_at")
    needs_refresh = force or (not cached) or is_models_cache_stale(synced_at)

    if not needs_refresh:
        return {
            "ok": True,
            "refreshed": False,
            "models": cached,
            "count": len(cached),
            "default_model": key_record.get("default_model") or "",
            "models_synced_at": synced_at,
            "message": f"已加载缓存模型列表（共 {len(cached)} 个）",
        }

    res = await fetch_upstream_models(
        base_url=key_record.get("base_url") or "",
        api_key=key_record.get("api_key") or "",
        api_format=key_record.get("api_format") or "openai",
        proxy_url=key_record.get("proxy_url") or "",
        proxy_username=key_record.get("proxy_username") or "",
        proxy_password=key_record.get("proxy_password") or "",
        proxy_name=key_record.get("proxy_name") or "",
        timeout=timeout,
    )
    if res.get("ok"):
        models = res.get("models") or []
        saved = db.save_llm_key_models(int(key_record["id"]), int(key_record["owner_user_id"]), models)
        return {
            "ok": True,
            "refreshed": True,
            "models": models,
            "count": len(models),
            "default_model": key_record.get("default_model") or "",
            "models_synced_at": (saved or {}).get("models_synced_at") or time.time(),
            "latency_ms": res.get("latency_ms"),
            "message": res.get("message") or f"已同步 {len(models)} 个模型",
        }

    db.touch_llm_key_test(int(key_record["id"]), error=res.get("message") or "")
    return {
        "ok": False,
        "refreshed": False,
        "fallback_cached": bool(cached),
        "models": cached,
        "count": len(cached),
        "default_model": key_record.get("default_model") or "",
        "models_synced_at": synced_at,
        "message": res.get("message") or "拉取模型列表失败",
    }


async def test_llm_connection(key_record: Dict[str, Any], timeout: float = 15.0) -> Dict[str, Any]:
    """Probe the upstream provider endpoint using the stored key and optional proxy, persisting fetched models."""
    res = await fetch_upstream_models(
        base_url=key_record.get("base_url") or "",
        api_key=key_record.get("api_key") or "",
        api_format=key_record.get("api_format") or "openai",
        proxy_url=key_record.get("proxy_url") or "",
        proxy_username=key_record.get("proxy_username") or "",
        proxy_password=key_record.get("proxy_password") or "",
        proxy_name=key_record.get("proxy_name") or "",
        timeout=timeout,
    )
    if res.get("ok"):
        models = res.get("models") or []
        db.save_llm_key_models(int(key_record["id"]), int(key_record["owner_user_id"]), models)
        via = f"，经代理 {key_record.get('proxy_name')}" if key_record.get("proxy_url") and key_record.get("proxy_name") else ""
        return {
            "ok": True,
            "status_code": res.get("status_code"),
            "latency_ms": res.get("latency_ms"),
            "models": models,
            "count": len(models),
            "message": f"连接成功 ({res.get('latency_ms')} ms，已同步 {len(models)} 个模型{via})",
        }
    db.touch_llm_key_test(int(key_record["id"]), error=res.get("message") or "")
    return {
        "ok": False,
        "status_code": res.get("status_code"),
        "latency_ms": res.get("latency_ms"),
        "message": res.get("message") or "连接失败",
    }


async def proxy_llm_request(request: Request, subpath: str):
    """Forward an LLM API request from a guest machine to the upstream provider via optional proxy."""
    relay_token, from_query_key = _extract_relay_token(request)
    if not relay_token:
        return JSONResponse(
            status_code=401,
            content={
                "error": {
                    "message": "缺少平台大模型转发令牌（请使用 Authorization: Bearer cp_llm_... 或 x-api-key 请求头）",
                    "type": "authentication_error",
                }
            },
        )

    key_rec = db.resolve_llm_key_by_relay_token(relay_token)
    if not key_rec:
        return JSONResponse(
            status_code=401,
            content={
                "error": {
                    "message": "无效、已禁用或所属用户已停用的大模型转发令牌",
                    "type": "authentication_error",
                }
            },
        )

    upstream_url = build_upstream_url(
        key_rec["base_url"],
        subpath,
        api_format=key_rec.get("api_format") or "openai",
    )

    # Preserve query params, stripping ?key= if it held the relay token
    q_items = [
        (k, v)
        for k, v in request.query_params.multi_items()
        if not (from_query_key and k.lower() == "key")
    ]
    if q_items:
        sep = "&" if "?" in upstream_url else "?"
        upstream_url = f"{upstream_url}{sep}{urlencode(q_items)}"

    fwd_headers: Dict[str, str] = {}
    for k, v in request.headers.items():
        kl = k.lower()
        if kl in _HOP_BY_HOP_HEADERS or kl in ("authorization", "x-api-key", "x-goog-api-key"):
            continue
        fwd_headers[k] = v

    _inject_upstream_auth(
        fwd_headers,
        key_rec["api_key"],
        key_rec.get("api_format") or "openai",
    )

    proxy_str = build_httpx_proxy_url(
        key_rec.get("proxy_url") or "",
        key_rec.get("proxy_username") or "",
        key_rec.get("proxy_password") or "",
    )
    client_kwargs: Dict[str, Any] = {
        "timeout": httpx.Timeout(connect=20.0, read=300.0, write=60.0, pool=20.0),
        "follow_redirects": True,
    }
    if proxy_str:
        client_kwargs["proxy"] = proxy_str

    body = await request.body()
    client = httpx.AsyncClient(**client_kwargs)
    try:
        req = client.build_request(
            method=request.method,
            url=upstream_url,
            headers=fwd_headers,
            content=body if body else None,
        )
        upstream_resp = await client.send(req, stream=True)
    except Exception as exc:
        await client.aclose()
        err_msg = f"上游请求转发失败: {exc}"
        logger.warning("LLM relay error for key_id=%s (%s): %s", key_rec["id"], key_rec["name"], err_msg)
        db.touch_llm_key_usage(int(key_rec["id"]), error=err_msg)
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "message": err_msg,
                    "type": "upstream_error",
                }
            },
        )

    resp_headers: Dict[str, str] = {}
    for k, v in upstream_resp.headers.items():
        if k.lower() in _RESPONSE_SKIP_HEADERS:
            continue
        resp_headers[k] = v

    status_code = upstream_resp.status_code
    media_type = upstream_resp.headers.get("content-type")
    if status_code >= 400:
        db.touch_llm_key_usage(int(key_rec["id"]), error=f"HTTP {status_code}")
    else:
        db.touch_llm_key_usage(int(key_rec["id"]), error="")

    async def _stream_body():
        try:
            async for chunk in upstream_resp.aiter_bytes():
                yield chunk
        finally:
            await upstream_resp.aclose()
            await client.aclose()

    return StreamingResponse(
        _stream_body(),
        status_code=status_code,
        headers=resp_headers,
        media_type=media_type,
    )
