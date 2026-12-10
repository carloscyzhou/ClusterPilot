from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import Depends, Header, HTTPException, Request

from app import database as db
from app.config import MCP_API_KEY


def _extract_bearer(authorization: Optional[str]) -> str:
    if not authorization:
        return ""
    parts = authorization.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


def get_client_ip(request: Optional[Request]) -> str:
    if not request:
        return ""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else ""


def get_current_user(authorization: Optional[str] = Header(default=None)) -> Dict[str, Any]:
    token = _extract_bearer(authorization)
    if not token:
        raise HTTPException(status_code=401, detail="请先登录")
    user = db.get_user_by_session_token(token)
    if not user:
        raise HTTPException(status_code=401, detail="登录已过期或无效，请重新登录")
    return user


def require_admin(user: Dict[str, Any] = Depends(get_current_user)) -> Dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="仅管理员可执行此操作")
    return user


def resolve_mcp_actor(
    authorization: Optional[str] = None,
    api_key_query: Optional[str] = None,
    ip_address: str = "",
    x_api_key: Optional[str] = None,
    token_query: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Authenticate an MCP request using:
    1. Personal user MCP key (cp_mcp_...) -> attributes action to that user + key name.
    2. Global CLUSTERPILOT_MCP_API_KEY env var (if configured) -> attributes to system-mcp.
    Accepts Authorization: Bearer <key>, X-API-Key header, ?api_key=<key>, or ?token=<key>.
    """
    token = (
        _extract_bearer(authorization)
        or (x_api_key or "").strip()
        or (api_key_query or "").strip()
        or (token_query or "").strip()
    )
    if token:
        resolved = db.resolve_mcp_key(token)
        if resolved:
            u = resolved["user"]
            return {
                "user_id": u["id"],
                "username": u["username"],
                "role": u["role"],
                "source": "mcp",
                "mcp_key_name": resolved["key_name"],
                "ip_address": ip_address,
            }
        if MCP_API_KEY and token == MCP_API_KEY:
            return {
                "user_id": None,
                "username": "mcp-env-admin",
                "role": "admin",
                "source": "mcp",
                "mcp_key_name": "env:CLUSTERPILOT_MCP_API_KEY",
                "ip_address": ip_address,
            }
        raise HTTPException(status_code=401, detail="无效或已过期的 MCP Key")

    raise HTTPException(
        status_code=401,
        detail="缺少 MCP Key：请在控制台「MCP 接入」页面生成个人 MCP Key 并通过 Authorization: Bearer <key> 传入",
    )


def audit_web(
    user: Dict[str, Any],
    action: str,
    target_type: str = "",
    target_id: Any = "",
    target_name: str = "",
    detail: str = "",
    request: Optional[Request] = None,
) -> None:
    db.record_audit_log(
        action=action,
        username=user.get("username", "unknown"),
        user_id=user.get("id"),
        source="web",
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        detail=detail,
        ip_address=get_client_ip(request),
    )


def audit_actor(
    actor: Optional[Dict[str, Any]],
    action: str,
    target_type: str = "",
    target_id: Any = "",
    target_name: str = "",
    detail: str = "",
) -> None:
    a = actor or {}
    db.record_audit_log(
        action=action,
        username=a.get("username", "system"),
        user_id=a.get("user_id"),
        source=a.get("source", "system"),
        mcp_key_name=a.get("mcp_key_name", ""),
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
        detail=detail,
        ip_address=a.get("ip_address", ""),
    )
