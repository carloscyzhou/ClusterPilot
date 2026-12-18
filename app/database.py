from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from app.config import DB_PATH, METRICS_RETENTION_HOURS, ensure_dirs
from app.crypto import decrypt_secret, encrypt_secret
from app.models import OccupancyConfig

_lock = threading.RLock()


def _now() -> float:
    return time.time()


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
    return f"pbkdf2_sha256${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, salt, expected = stored_hash.split("$", 2)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 120_000)
        return hmac.compare_digest(dk.hex(), expected)
    except Exception:
        return False


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _get_conn() -> sqlite3.Connection:
    ensure_dirs()
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def db_session() -> Iterator[sqlite3.Connection]:
    with _lock:
        conn = _get_conn()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def _ensure_column(conn: sqlite3.Connection, table: str, col: str, ddl: str) -> None:
    cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if col not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")


def init_db() -> None:
    with db_session() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'member',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                last_login_at REAL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT NOT NULL UNIQUE,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS mcp_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                key_prefix TEXT NOT NULL,
                key_hash TEXT NOT NULL UNIQUE,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at REAL NOT NULL,
                last_used_at REAL,
                expires_at REAL
            );

            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts REAL NOT NULL,
                user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                username TEXT NOT NULL DEFAULT 'system',
                source TEXT NOT NULL DEFAULT 'web',
                mcp_key_name TEXT NOT NULL DEFAULT '',
                action TEXT NOT NULL,
                target_type TEXT NOT NULL DEFAULT '',
                target_id TEXT NOT NULL DEFAULT '',
                target_name TEXT NOT NULL DEFAULT '',
                detail TEXT NOT NULL DEFAULT '',
                ip_address TEXT NOT NULL DEFAULT ''
            );

            CREATE INDEX IF NOT EXISTS idx_audit_logs_ts ON audit_logs(ts DESC);
            CREATE INDEX IF NOT EXISTS idx_audit_logs_user ON audit_logs(username, ts DESC);

            CREATE TABLE IF NOT EXISTS servers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                host TEXT NOT NULL,
                port INTEGER NOT NULL DEFAULT 22,
                username TEXT NOT NULL,
                password_enc TEXT NOT NULL,
                work_dir TEXT NOT NULL DEFAULT '~/clusterpilot_tasks',
                max_concurrent_tasks INTEGER NOT NULL DEFAULT 2,
                release_at REAL,
                release_buffer_minutes INTEGER NOT NULL DEFAULT 10,
                tags_json TEXT NOT NULL DEFAULT '[]',
                notes TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'unknown',
                last_metrics_json TEXT NOT NULL DEFAULT '{}',
                last_heartbeat REAL,
                last_error TEXT NOT NULL DEFAULT '',
                occupancy_config_json TEXT NOT NULL DEFAULT '{}',
                occupancy_status TEXT NOT NULL DEFAULT 'stopped',
                occupancy_pid INTEGER,
                occupancy_deployed_hash TEXT NOT NULL DEFAULT '',
                occupancy_error TEXT NOT NULL DEFAULT '',
                idle_since REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                command TEXT NOT NULL,
                assign_mode TEXT NOT NULL DEFAULT 'auto',
                server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL,
                assigned_server_id INTEGER REFERENCES servers(id) ON DELETE SET NULL,
                gpu_count INTEGER NOT NULL DEFAULT 1,
                min_gpu_mem_mb INTEGER NOT NULL DEFAULT 0,
                gpu_indices TEXT NOT NULL DEFAULT '',
                allocated_gpus TEXT NOT NULL DEFAULT '',
                cpu_cores INTEGER NOT NULL DEFAULT 1,
                estimated_duration_minutes INTEGER NOT NULL DEFAULT 60,
                priority INTEGER NOT NULL DEFAULT 5,
                env_vars_json TEXT NOT NULL DEFAULT '{}',
                upload_filename TEXT NOT NULL DEFAULT '',
                upload_path TEXT NOT NULL DEFAULT '',
                remote_dir TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                pid INTEGER,
                pgid INTEGER,
                exit_code INTEGER,
                resource_usage_json TEXT NOT NULL DEFAULT '{}',
                error_message TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                created_by_username TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                started_at REAL,
                finished_at REAL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS metric_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                server_id INTEGER NOT NULL REFERENCES servers(id) ON DELETE CASCADE,
                ts REAL NOT NULL,
                cpu_percent REAL NOT NULL DEFAULT 0,
                mem_percent REAL NOT NULL DEFAULT 0,
                gpu_util_avg REAL NOT NULL DEFAULT 0,
                gpu_mem_percent REAL NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_metric_history_server_ts
                ON metric_history(server_id, ts);

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS proxies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                url TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS colab_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL DEFAULT '',
                access_token_enc TEXT NOT NULL DEFAULT '',
                refresh_token_enc TEXT NOT NULL DEFAULT '',
                token_expires_at REAL NOT NULL DEFAULT 0,
                proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL,
                current_balance REAL NOT NULL DEFAULT 0,
                consumption_rate_hourly REAL NOT NULL DEFAULT 0,
                assignments_count INTEGER NOT NULL DEFAULT 0,
                last_synced_at REAL,
                last_error TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resource_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                description TEXT NOT NULL DEFAULT '',
                created_by_user_id INTEGER,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS resource_group_members (
                group_id INTEGER NOT NULL REFERENCES resource_groups(id) ON DELETE CASCADE,
                user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                PRIMARY KEY (group_id, user_id)
            );

            CREATE TABLE IF NOT EXISTS resource_group_resources (
                group_id INTEGER NOT NULL REFERENCES resource_groups(id) ON DELETE CASCADE,
                resource_type TEXT NOT NULL,
                resource_id INTEGER NOT NULL,
                PRIMARY KEY (group_id, resource_type, resource_id)
            );

            CREATE TABLE IF NOT EXISTS llm_keys (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                provider TEXT NOT NULL,
                name TEXT NOT NULL,
                base_url TEXT NOT NULL,
                api_format TEXT NOT NULL DEFAULT 'openai',
                api_key_enc TEXT NOT NULL,
                api_key_masked TEXT NOT NULL DEFAULT '',
                relay_token_enc TEXT NOT NULL,
                relay_token_hash TEXT NOT NULL UNIQUE,
                relay_token_prefix TEXT NOT NULL DEFAULT '',
                default_model TEXT NOT NULL DEFAULT '',
                models_json TEXT NOT NULL DEFAULT '[]',
                models_synced_at REAL,
                proxy_id INTEGER REFERENCES proxies(id) ON DELETE SET NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                request_count INTEGER NOT NULL DEFAULT 0,
                last_used_at REAL,
                last_error TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE(owner_user_id, name)
            );

            CREATE INDEX IF NOT EXISTS idx_llm_keys_owner
                ON llm_keys(owner_user_id, id DESC);
            CREATE INDEX IF NOT EXISTS idx_llm_keys_relay_hash
                ON llm_keys(relay_token_hash);
            """
        )

        # Safe migrations for pre-existing databases
        _ensure_column(conn, "servers", "release_at", "REAL")
        _ensure_column(conn, "servers", "release_buffer_minutes", "INTEGER NOT NULL DEFAULT 10")
        _ensure_column(conn, "servers", "env_status", "TEXT NOT NULL DEFAULT 'pending'")
        _ensure_column(conn, "servers", "env_message", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "ssh_fingerprint", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "sort_order", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "servers", "use_proxy", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "servers", "proxy_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "proxy_id", "INTEGER REFERENCES proxies(id) ON DELETE SET NULL")
        _ensure_column(conn, "servers", "auth_type", "TEXT NOT NULL DEFAULT 'password'")
        _ensure_column(conn, "servers", "ssh_private_key_enc", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "ssh_key_passphrase_enc", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "provider", "TEXT NOT NULL DEFAULT 'ssh'")
        _ensure_column(conn, "servers", "colab_account_id", "INTEGER REFERENCES colab_accounts(id) ON DELETE SET NULL")
        _ensure_column(conn, "servers", "colab_endpoint", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "colab_accelerator", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "colab_high_mem", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "servers", "colab_runtime_url", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "colab_runtime_token_enc", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "colab_token_expires_at", "REAL")
        _ensure_column(conn, "servers", "colab_auto_stop_minutes", "INTEGER NOT NULL DEFAULT 15")
        _ensure_column(conn, "proxies", "username", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "proxies", "password_enc", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "estimated_duration_minutes", "INTEGER NOT NULL DEFAULT 60")
        _ensure_column(conn, "tasks", "created_by_user_id", "INTEGER")
        _ensure_column(conn, "tasks", "created_by_username", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "colab_account_id", "INTEGER")
        _ensure_column(conn, "tasks", "colab_accelerator", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "tasks", "colab_high_mem", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "users", "email", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "owner_user_id", "INTEGER")
        _ensure_column(conn, "servers", "owner_username", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "servers", "expiry_notified_release_at", "REAL")
        _ensure_column(conn, "servers", "expiry_reminder_hours_json", "TEXT NOT NULL DEFAULT '[24]'")
        _ensure_column(conn, "servers", "expiry_notified_hours_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "colab_accounts", "owner_user_id", "INTEGER")
        _ensure_column(conn, "colab_accounts", "owner_username", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "colab_accounts", "eligible_gpus_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "colab_accounts", "eligible_tpus_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "tasks", "colab_auto_stop_minutes", "INTEGER NOT NULL DEFAULT 15")
        _ensure_column(conn, "tasks", "queue_order", "INTEGER NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "consumed_cu", "REAL NOT NULL DEFAULT 0")
        _ensure_column(conn, "tasks", "assigned_server_name", "TEXT NOT NULL DEFAULT ''")
        _ensure_column(conn, "llm_keys", "models_json", "TEXT NOT NULL DEFAULT '[]'")
        _ensure_column(conn, "llm_keys", "models_synced_at", "REAL")

        # Backfill assigned_server_name on historical tasks and purge dead released Colab VMs
        conn.execute(
            """
            UPDATE tasks
            SET assigned_server_name = COALESCE(
                (SELECT s.name FROM servers s WHERE s.id = COALESCE(tasks.assigned_server_id, tasks.server_id)),
                ''
            )
            WHERE (assigned_server_name IS NULL OR assigned_server_name = '')
              AND (assigned_server_id IS NOT NULL OR server_id IS NOT NULL)
            """
        )
        conn.execute(
            "DELETE FROM servers WHERE provider = 'colab' AND (colab_endpoint IS NULL OR TRIM(colab_endpoint) = '')"
        )

        # Recover any servers left in 'checking' state across server restarts
        conn.execute("UPDATE servers SET env_status = 'pending' WHERE env_status = 'checking'")

        # Seed default admin if no users exist yet
        cnt = conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]
        if cnt == 0:
            admin_user = os.environ.get("CLUSTERPILOT_ADMIN_USER", "admin").strip() or "admin"
            admin_pw = os.environ.get("CLUSTERPILOT_ADMIN_PASSWORD", "admin123").strip() or "admin123"
            conn.execute(
                """
                INSERT INTO users (username, display_name, password_hash, role, is_active, created_at)
                VALUES (?, ?, ?, 'admin', 1, ?)
                """,
                (admin_user, "系统管理员", hash_password(admin_pw), _now()),
            )


def _loads(raw: Optional[str], default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _user_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "email": row["email"] if "email" in keys else "",
        "role": row["role"],
        "is_active": bool(row["is_active"]),
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
    }


def _colab_emails_map_conn(conn: sqlite3.Connection) -> Dict[int, str]:
    rows = conn.execute("SELECT id, email FROM colab_accounts").fetchall()
    return {int(r["id"]): str(r["email"] or "") for r in rows}


def _server_row_to_dict(
    row: sqlite3.Row,
    include_password: bool = False,
    proxies_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    colab_emails_by_id: Optional[Dict[int, str]] = None,
) -> Dict[str, Any]:
    occ_cfg = OccupancyConfig(**_loads(row["occupancy_config_json"], {})).model_dump()
    release_at = row["release_at"]
    now = _now()
    remaining_seconds: Optional[int] = None
    is_expired = False
    is_expiring_soon = False
    if release_at is not None:
        rem = int(float(release_at) - now)
        remaining_seconds = max(0, rem)
        is_expired = rem <= 0
        is_expiring_soon = 0 < rem <= 86400

    keys = row.keys()
    proxy_id = row["proxy_id"] if "proxy_id" in keys else None
    proxy_name = ""
    proxy_url = row["proxy_url"] if "proxy_url" in keys else ""
    proxy_username = ""
    proxy_password = ""
    use_proxy = bool(row["use_proxy"]) if "use_proxy" in keys else False
    if proxy_id is not None and proxies_by_id and int(proxy_id) in proxies_by_id:
        p = proxies_by_id[int(proxy_id)]
        proxy_name = p["name"]
        proxy_url = p["url"]
        proxy_username = p.get("username") or ""
        if include_password and p.get("password_enc"):
            proxy_password = decrypt_secret(p["password_enc"])
        use_proxy = True

    data: Dict[str, Any] = {
        "id": row["id"],
        "name": row["name"],
        "host": row["host"],
        "port": row["port"],
        "username": row["username"],
        "work_dir": row["work_dir"],
        "max_concurrent_tasks": row["max_concurrent_tasks"],
        "release_at": release_at,
        "release_buffer_minutes": row["release_buffer_minutes"],
        "remaining_seconds": remaining_seconds,
        "is_expired": is_expired,
        "is_expiring_soon": is_expiring_soon,
        "expiry_notified_release_at": row["expiry_notified_release_at"] if "expiry_notified_release_at" in keys else None,
        "expiry_reminder_hours": _loads(row["expiry_reminder_hours_json"], [24]) if "expiry_reminder_hours_json" in keys else [24],
        "expiry_notified_hours": _loads(row["expiry_notified_hours_json"], []) if "expiry_notified_hours_json" in keys else [],
        "owner_user_id": row["owner_user_id"] if "owner_user_id" in keys else None,
        "owner_username": row["owner_username"] if "owner_username" in keys else "",
        "tags": _loads(row["tags_json"], []),
        "notes": row["notes"],
        "status": row["status"],
        "last_metrics": _loads(row["last_metrics_json"], {}),
        "last_heartbeat": row["last_heartbeat"],
        "last_error": row["last_error"],
        "occupancy_config": occ_cfg,
        "occupancy_status": row["occupancy_status"],
        "occupancy_pid": row["occupancy_pid"],
        "occupancy_deployed_hash": row["occupancy_deployed_hash"],
        "occupancy_error": row["occupancy_error"],
        "env_status": row["env_status"] if "env_status" in keys else "pending",
        "env_message": row["env_message"] if "env_message" in keys else "",
        "ssh_fingerprint": row["ssh_fingerprint"] if "ssh_fingerprint" in keys else "",
        "auth_type": (row["auth_type"] if "auth_type" in keys and row["auth_type"] else "password"),
        "has_ssh_key": bool(row["ssh_private_key_enc"]) if "ssh_private_key_enc" in keys else False,
        "has_ssh_passphrase": bool(row["ssh_key_passphrase_enc"]) if "ssh_key_passphrase_enc" in keys else False,
        "provider": (row["provider"] if "provider" in keys and row["provider"] else "ssh"),
        "colab_account_id": row["colab_account_id"] if "colab_account_id" in keys else None,
        "colab_account_email": (
            colab_emails_by_id.get(int(row["colab_account_id"]), "")
            if (colab_emails_by_id and "colab_account_id" in keys and row["colab_account_id"] is not None)
            else ""
        ),
        "colab_endpoint": row["colab_endpoint"] if "colab_endpoint" in keys else "",
        "colab_accelerator": row["colab_accelerator"] if "colab_accelerator" in keys else "",
        "colab_high_mem": bool(row["colab_high_mem"]) if "colab_high_mem" in keys else False,
        "colab_runtime_url": row["colab_runtime_url"] if "colab_runtime_url" in keys else "",
        "colab_token_expires_at": row["colab_token_expires_at"] if "colab_token_expires_at" in keys else None,
        "colab_auto_stop_minutes": row["colab_auto_stop_minutes"] if "colab_auto_stop_minutes" in keys else 15,
        "queue_order": row["queue_order"] if "queue_order" in keys else 0,
        "consumed_cu": float(row["consumed_cu"] or 0.0) if "consumed_cu" in keys else 0.0,
        "sort_order": row["sort_order"] if "sort_order" in keys else 0,
        "proxy_id": proxy_id,
        "proxy_name": proxy_name,
        "use_proxy": use_proxy,
        "proxy_url": proxy_url,
        "proxy_username": proxy_username,
        "idle_since": row["idle_since"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_password:
        data["password"] = decrypt_secret(row["password_enc"]) if row["password_enc"] else ""
        data["ssh_private_key"] = decrypt_secret(row["ssh_private_key_enc"]) if ("ssh_private_key_enc" in keys and row["ssh_private_key_enc"]) else ""
        data["ssh_key_passphrase"] = decrypt_secret(row["ssh_key_passphrase_enc"]) if ("ssh_key_passphrase_enc" in keys and row["ssh_key_passphrase_enc"]) else ""
        data["colab_runtime_token"] = decrypt_secret(row["colab_runtime_token_enc"]) if ("colab_runtime_token_enc" in keys and row["colab_runtime_token_enc"]) else ""
        data["proxy_password"] = proxy_password
    return data


def _task_row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    keys = row.keys()
    return {
        "id": row["id"],
        "name": row["name"],
        "command": row["command"],
        "assign_mode": row["assign_mode"],
        "server_id": row["server_id"],
        "assigned_server_id": row["assigned_server_id"],
        "assigned_server_name": row["assigned_server_name"] if "assigned_server_name" in keys else "",
        "colab_account_id": row["colab_account_id"] if "colab_account_id" in keys else None,
        "colab_accelerator": row["colab_accelerator"] if "colab_accelerator" in keys else "",
        "colab_high_mem": bool(row["colab_high_mem"]) if "colab_high_mem" in keys else False,
        "colab_auto_stop_minutes": row["colab_auto_stop_minutes"] if "colab_auto_stop_minutes" in keys else 15,
        "queue_order": row["queue_order"] if "queue_order" in keys else 0,
        "consumed_cu": float(row["consumed_cu"] or 0.0) if "consumed_cu" in keys else 0.0,
        "gpu_count": row["gpu_count"],
        "min_gpu_mem_mb": row["min_gpu_mem_mb"],
        "gpu_indices": row["gpu_indices"],
        "allocated_gpus": row["allocated_gpus"],
        "cpu_cores": row["cpu_cores"],
        "estimated_duration_minutes": row["estimated_duration_minutes"],
        "priority": row["priority"],
        "env_vars": _loads(row["env_vars_json"], {}),
        "upload_filename": row["upload_filename"],
        "upload_path": row["upload_path"],
        "remote_dir": row["remote_dir"],
        "status": row["status"],
        "pid": row["pid"],
        "pgid": row["pgid"],
        "exit_code": row["exit_code"],
        "resource_usage": _loads(row["resource_usage_json"], {}),
        "error_message": row["error_message"],
        "notes": row["notes"],
        "created_by_user_id": row["created_by_user_id"],
        "created_by_username": row["created_by_username"],
        "created_at": row["created_at"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "updated_at": row["updated_at"],
    }


# ---------------- Users & Sessions ----------------

def create_user(username: str, password: str, display_name: str = "", role: str = "member", email: str = "") -> Dict[str, Any]:
    now = _now()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO users (username, display_name, email, password_hash, role, is_active, created_at)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (username, display_name or username, (email or "").strip(), hash_password(password), role, now),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _user_row_to_dict(row)


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute(
            "SELECT * FROM users WHERE LOWER(username) = LOWER(?)",
            (username,),
        ).fetchone()
        if not row or not row["is_active"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (_now(), row["id"]))
        row = conn.execute("SELECT * FROM users WHERE id = ?", (row["id"],)).fetchone()
        return _user_row_to_dict(row)


def list_users() -> List[Dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
        return [_user_row_to_dict(r) for r in rows]


def get_user(user_id: int) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _user_row_to_dict(row) if row else None


def update_user(user_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    if "display_name" in updates and updates["display_name"] is not None:
        fields.append("display_name = ?")
        values.append(updates["display_name"])
    if "email" in updates and updates["email"] is not None:
        fields.append("email = ?")
        values.append(str(updates["email"]).strip())
    if "role" in updates and updates["role"] is not None:
        fields.append("role = ?")
        values.append(updates["role"])
    if "is_active" in updates and updates["is_active"] is not None:
        fields.append("is_active = ?")
        values.append(1 if updates["is_active"] else 0)
    if "password" in updates and updates["password"]:
        fields.append("password_hash = ?")
        values.append(hash_password(updates["password"]))
    if not fields:
        return get_user(user_id)
    values.append(user_id)
    with db_session() as conn:
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _user_row_to_dict(row) if row else None


def change_user_password(user_id: int, old_password: str, new_password: str) -> Tuple[bool, str]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            return False, "用户不存在"
        if not verify_password(old_password, row["password_hash"]):
            return False, "原密码不正确"
        conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (hash_password(new_password), user_id))
        return True, "密码已更新"


def delete_user(user_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        return cur.rowcount > 0


def create_session(user_id: int, ttl_days: int = 14) -> str:
    raw_token = f"cp_sess_{secrets.token_urlsafe(32)}"
    now = _now()
    expires = now + ttl_days * 86400
    with db_session() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO sessions (user_id, token_hash, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (user_id, hash_token(raw_token), now, expires),
        )
    return raw_token


def get_user_by_session_token(raw_token: str) -> Optional[Dict[str, Any]]:
    if not raw_token:
        return None
    now = _now()
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT u.* FROM sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.token_hash = ? AND s.expires_at > ? AND u.is_active = 1
            """,
            (hash_token(raw_token), now),
        ).fetchone()
        return _user_row_to_dict(row) if row else None


def revoke_session(raw_token: str) -> None:
    if not raw_token:
        return
    with db_session() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(raw_token),))


# ---------------- Personal MCP Keys ----------------

def create_mcp_key(user_id: int, name: str, expires_in_days: Optional[int] = None) -> Dict[str, Any]:
    raw_key = f"cp_mcp_{secrets.token_urlsafe(28)}"
    prefix = raw_key[:14] + "..."
    now = _now()
    expires_at = (now + expires_in_days * 86400) if expires_in_days else None
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO mcp_keys (user_id, name, key_prefix, key_hash, is_active, created_at, expires_at)
            VALUES (?, ?, ?, ?, 1, ?, ?)
            """,
            (user_id, name, prefix, hash_token(raw_key), now, expires_at),
        )
        row = conn.execute("SELECT * FROM mcp_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
        result = dict(row)
        result.pop("key_hash", None)
        result["is_active"] = bool(result["is_active"])
        result["key"] = raw_key  # Plaintext shown only once on creation
        return result


def list_mcp_keys(user_id: Optional[int] = None) -> List[Dict[str, Any]]:
    with db_session() as conn:
        if user_id is not None:
            rows = conn.execute(
                """
                SELECT k.id, k.user_id, u.username, k.name, k.key_prefix, k.is_active,
                       k.created_at, k.last_used_at, k.expires_at
                FROM mcp_keys k
                JOIN users u ON u.id = k.user_id
                WHERE k.user_id = ?
                ORDER BY k.id DESC
                """,
                (user_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT k.id, k.user_id, u.username, k.name, k.key_prefix, k.is_active,
                       k.created_at, k.last_used_at, k.expires_at
                FROM mcp_keys k
                JOIN users u ON u.id = k.user_id
                ORDER BY k.id DESC
                """
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_active"] = bool(d["is_active"])
            out.append(d)
        return out


def update_mcp_key(
    key_id: int,
    user_id: Optional[int] = None,
    name: Optional[str] = None,
    expires_at: Optional[float] = None,
    update_expires_at: bool = False,
) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        if user_id is not None:
            existing = conn.execute(
                "SELECT id FROM mcp_keys WHERE id = ? AND user_id = ?",
                (key_id, user_id),
            ).fetchone()
        else:
            existing = conn.execute(
                "SELECT id FROM mcp_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
        if not existing:
            return None

        sets = []
        vals: List[Any] = []
        if name is not None:
            sets.append("name = ?")
            vals.append(name)
        if update_expires_at:
            sets.append("expires_at = ?")
            vals.append(expires_at)
        if sets:
            vals.append(key_id)
            conn.execute(f"UPDATE mcp_keys SET {', '.join(sets)} WHERE id = ?", tuple(vals))

        row = conn.execute(
            """
            SELECT k.id, k.user_id, u.username, k.name, k.key_prefix, k.is_active,
                   k.created_at, k.last_used_at, k.expires_at
            FROM mcp_keys k
            JOIN users u ON u.id = k.user_id
            WHERE k.id = ?
            """,
            (key_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["is_active"] = bool(d["is_active"])
        return d


def delete_mcp_key(key_id: int, user_id: Optional[int] = None) -> bool:
    with db_session() as conn:
        if user_id is not None:
            cur = conn.execute("DELETE FROM mcp_keys WHERE id = ? AND user_id = ?", (key_id, user_id))
        else:
            cur = conn.execute("DELETE FROM mcp_keys WHERE id = ?", (key_id,))
        return cur.rowcount > 0


def resolve_mcp_key(raw_key: str) -> Optional[Dict[str, Any]]:
    """Validate an MCP key and return {user, key_id, key_name}."""
    if not raw_key:
        return None
    now = _now()
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT k.id AS key_id, k.name AS key_name, k.expires_at, k.is_active AS key_active,
                   u.id, u.username, u.display_name, u.role, u.is_active, u.created_at, u.last_login_at
            FROM mcp_keys k
            JOIN users u ON u.id = k.user_id
            WHERE k.key_hash = ?
            """,
            (hash_token(raw_key),),
        ).fetchone()
        if not row or not row["key_active"] or not row["is_active"]:
            return None
        if row["expires_at"] is not None and float(row["expires_at"]) < now:
            return None
        conn.execute("UPDATE mcp_keys SET last_used_at = ? WHERE id = ?", (now, row["key_id"]))
        return {
            "key_id": row["key_id"],
            "key_name": row["key_name"],
            "user": {
                "id": row["id"],
                "username": row["username"],
                "display_name": row["display_name"] or row["username"],
                "role": row["role"],
                "is_active": bool(row["is_active"]),
            },
        }


# ---------------- Audit Logs ----------------

def record_audit_log(
    action: str,
    username: str = "system",
    user_id: Optional[int] = None,
    source: str = "web",
    mcp_key_name: str = "",
    target_type: str = "",
    target_id: Any = "",
    target_name: str = "",
    detail: str = "",
    ip_address: str = "",
) -> Dict[str, Any]:
    now = _now()
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO audit_logs (
                ts, user_id, username, source, mcp_key_name,
                action, target_type, target_id, target_name, detail, ip_address
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                user_id,
                username or "system",
                source,
                mcp_key_name or "",
                action,
                target_type,
                str(target_id) if target_id is not None else "",
                target_name or "",
                detail or "",
                ip_address or "",
            ),
        )
        row = conn.execute("SELECT * FROM audit_logs WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)


def list_audit_logs(
    username: Optional[str] = None,
    source: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
    viewer_user: Optional[Dict[str, Any]] = None,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if viewer_user and viewer_user.get("role") != "admin":
        v_uid = int(viewer_user["id"])
        vis_sids = sorted(get_visible_server_ids_for_user(viewer_user) or set())
        vis_cids = sorted(get_visible_colab_account_ids_for_user(viewer_user) or set())
        sys_parts = [f"a.target_type = 'task' AND a.target_id IN (SELECT id FROM tasks WHERE created_by_user_id = {v_uid})"]
        if vis_sids:
            sys_parts.append(f"a.target_type = 'server' AND a.target_id IN ({','.join(str(int(x)) for x in vis_sids)})")
        if vis_cids:
            sys_parts.append(f"a.target_type = 'colab' AND a.target_id IN ({','.join(str(int(x)) for x in vis_cids)})")
        sys_cond = " OR ".join(f"({p})" for p in sys_parts)
        clauses.append(f"(a.user_id = ? OR (a.source = 'system' AND ({sys_cond})))")
        params.append(v_uid)
    if username:
        unames = [x.strip() for x in username.split(",") if x.strip()]
        if len(unames) == 1:
            clauses.append("a.username LIKE ?")
            params.append(f"%{unames[0]}%")
        elif unames:
            placeholders = ",".join("?" for _ in unames)
            clauses.append(f"a.username IN ({placeholders})")
            params.extend(unames)
    if source:
        srcs = [x.strip() for x in source.split(",") if x.strip()]
        if len(srcs) == 1:
            clauses.append("a.source = ?")
            params.append(srcs[0])
        elif srcs:
            placeholders = ",".join("?" for _ in srcs)
            clauses.append(f"a.source IN ({placeholders})")
            params.extend(srcs)
    if action:
        clauses.append("a.action LIKE ?")
        params.append(f"%{action}%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 1000)))
    params.append(max(0, int(offset)))
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT a.*, COALESCE(NULLIF(u.display_name, ''), a.username) AS display_name "
            f"FROM audit_logs a LEFT JOIN users u ON u.id = a.user_id "
            f"{where} "
            f"ORDER BY a.ts DESC, a.id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------- Settings ----------------

def get_setting(key: str, default: Any = None) -> Any:
    with db_session() as conn:
        row = conn.execute("SELECT value_json FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        return _loads(row["value_json"], default)


def set_setting(key: str, value: Any) -> None:
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO settings (key, value_json) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json
            """,
            (key, json.dumps(value, ensure_ascii=False)),
        )


def get_user_preferences(user_id: int) -> Dict[str, Any]:
    raw = get_setting(f"user_prefs:{int(user_id)}", {})
    return raw if isinstance(raw, dict) else {}


def set_user_preferences(user_id: int, updates: Dict[str, Any]) -> Dict[str, Any]:
    cur = get_user_preferences(user_id)
    for k, v in (updates or {}).items():
        if k in ("server_sort_mode",):
            cur[k] = str(v or "custom")
    set_setting(f"user_prefs:{int(user_id)}", cur)
    return cur


def get_default_occupancy_config(user_id: Optional[int] = None) -> Dict[str, Any]:
    with db_session() as conn:
        if user_id is not None:
            urow = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (f"user_occ_default:{int(user_id)}",),
            ).fetchone()
            if urow:
                return OccupancyConfig(**_loads(urow["value_json"], {})).model_dump()
        row = conn.execute(
            "SELECT value_json FROM settings WHERE key = 'default_occupancy_config'"
        ).fetchone()
        if not row:
            return OccupancyConfig().model_dump()
        return OccupancyConfig(**_loads(row["value_json"], {})).model_dump()


def set_default_occupancy_config(cfg: Dict[str, Any], user_id: Optional[int] = None) -> Dict[str, Any]:
    validated = OccupancyConfig(**cfg).model_dump()
    key = f"user_occ_default:{int(user_id)}" if user_id is not None else "default_occupancy_config"
    with db_session() as conn:
        conn.execute(
            "INSERT INTO settings (key, value_json) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json",
            (key, json.dumps(validated)),
        )
    return validated


# ---------------- Network Proxies ----------------

def _proxy_row_to_dict(row: sqlite3.Row, include_password: bool = False) -> Dict[str, Any]:
    keys = row.keys()
    pw_enc = row["password_enc"] if "password_enc" in keys else ""
    data: Dict[str, Any] = {
        "id": row["id"],
        "name": row["name"],
        "url": row["url"],
        "username": row["username"] if "username" in keys else "",
        "has_password": bool(pw_enc),
        "notes": row["notes"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_password:
        data["password"] = decrypt_secret(pw_enc) if pw_enc else ""
    return data


def _proxies_map_conn(conn: sqlite3.Connection) -> Dict[int, Dict[str, Any]]:
    rows = conn.execute("SELECT * FROM proxies ORDER BY id ASC").fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def list_proxies() -> List[Dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute("SELECT * FROM proxies ORDER BY id ASC").fetchall()
        return [_proxy_row_to_dict(r) for r in rows]


def get_proxy(proxy_id: int, include_password: bool = False) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
        return _proxy_row_to_dict(row, include_password=include_password) if row else None


def create_proxy(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    pw = data.get("password") or ""
    pw_enc = encrypt_secret(pw) if pw else ""
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO proxies (name, url, username, password_enc, notes, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                data["name"].strip(),
                data["url"].strip(),
                (data.get("username") or "").strip(),
                pw_enc,
                (data.get("notes") or "").strip(),
                now,
                now,
            ),
        )
        row = conn.execute("SELECT * FROM proxies WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _proxy_row_to_dict(row)


def update_proxy(proxy_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    for col in ("name", "url", "notes"):
        if col in updates and updates[col] is not None:
            fields.append(f"{col} = ?")
            values.append(str(updates[col]).strip())
    if updates.get("clear_auth"):
        fields.append("username = ''")
        fields.append("password_enc = ''")
    else:
        if "username" in updates and updates["username"] is not None:
            fields.append("username = ?")
            values.append(str(updates["username"]).strip())
        if "password" in updates and updates["password"]:
            fields.append("password_enc = ?")
            values.append(encrypt_secret(str(updates["password"])))
    if not fields:
        return get_proxy(proxy_id)
    fields.append("updated_at = ?")
    values.append(_now())
    values.append(proxy_id)
    with db_session() as conn:
        conn.execute(f"UPDATE proxies SET {', '.join(fields)} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
        return _proxy_row_to_dict(row) if row else None


def delete_proxy(proxy_id: int) -> bool:
    with db_session() as conn:
        conn.execute("UPDATE servers SET proxy_id = NULL, use_proxy = 0 WHERE proxy_id = ?", (proxy_id,))
        conn.execute("UPDATE colab_accounts SET proxy_id = NULL WHERE proxy_id = ?", (proxy_id,))
        conn.execute("UPDATE llm_keys SET proxy_id = NULL WHERE proxy_id = ?", (proxy_id,))
        cur = conn.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))
        return cur.rowcount > 0


# ---------------- Google Colab Accounts ----------------

def _colab_account_row_to_dict(
    row: sqlite3.Row,
    include_secrets: bool = False,
    proxies_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    proxy_id = row["proxy_id"]
    proxy_name = ""
    proxy_url = ""
    proxy_username = ""
    proxy_password = ""
    if proxy_id is not None and proxies_by_id and int(proxy_id) in proxies_by_id:
        p = proxies_by_id[int(proxy_id)]
        proxy_name = p["name"]
        proxy_url = p["url"]
        proxy_username = p.get("username") or ""
        if include_secrets and p.get("password_enc"):
            proxy_password = decrypt_secret(p["password_enc"])
    keys = row.keys()
    egpus = _loads(row["eligible_gpus_json"], []) if "eligible_gpus_json" in keys else []
    etpus = _loads(row["eligible_tpus_json"], []) if "eligible_tpus_json" in keys else []
    if not isinstance(egpus, list):
        egpus = []
    if not isinstance(etpus, list):
        etpus = []
    data: Dict[str, Any] = {
        "id": row["id"],
        "email": row["email"],
        "display_name": row["display_name"] or row["email"],
        "proxy_id": proxy_id,
        "proxy_name": proxy_name,
        "proxy_url": proxy_url,
        "proxy_username": proxy_username,
        "current_balance": float(row["current_balance"] or 0.0),
        "consumption_rate_hourly": float(row["consumption_rate_hourly"] or 0.0),
        "assignments_count": int(row["assignments_count"] or 0),
        "eligible_gpus": egpus,
        "eligible_tpus": etpus,
        "eligible_accelerators": list(egpus) + list(etpus) + ["NONE"],
        "last_synced_at": row["last_synced_at"],
        "last_error": row["last_error"] or "",
        "token_expires_at": float(row["token_expires_at"] or 0.0),
        "owner_user_id": row["owner_user_id"] if "owner_user_id" in keys else None,
        "owner_username": row["owner_username"] if "owner_username" in keys else "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_secrets:
        data["access_token"] = decrypt_secret(row["access_token_enc"]) if row["access_token_enc"] else ""
        data["refresh_token"] = decrypt_secret(row["refresh_token_enc"]) if row["refresh_token_enc"] else ""
        data["proxy_password"] = proxy_password
    return data


def list_colab_accounts(include_secrets: bool = False) -> List[Dict[str, Any]]:
    with db_session() as conn:
        pmap = _proxies_map_conn(conn)
        rows = conn.execute("SELECT * FROM colab_accounts ORDER BY id ASC").fetchall()
        return [_colab_account_row_to_dict(r, include_secrets=include_secrets, proxies_by_id=pmap) for r in rows]


def get_colab_account(account_id: int, include_secrets: bool = False) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM colab_accounts WHERE id = ?", (account_id,)).fetchone()
        if not row:
            return None
        pmap = _proxies_map_conn(conn)
        return _colab_account_row_to_dict(row, include_secrets=include_secrets, proxies_by_id=pmap)


def upsert_colab_account(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    email = str(data["email"]).strip().lower()
    display_name = str(data.get("display_name") or email).strip()
    at_enc = encrypt_secret(data.get("access_token") or "") if data.get("access_token") else ""
    rt_enc = encrypt_secret(data.get("refresh_token") or "") if data.get("refresh_token") else ""
    exp = float(data.get("token_expires_at") or 0.0)
    proxy_id = int(data["proxy_id"]) if data.get("proxy_id") else None

    with db_session() as conn:
        existing = conn.execute("SELECT * FROM colab_accounts WHERE lower(email) = ?", (email,)).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE colab_accounts
                SET display_name = ?, access_token_enc = ?,
                    refresh_token_enc = CASE WHEN ? != '' THEN ? ELSE refresh_token_enc END,
                    token_expires_at = ?, proxy_id = ?, last_error = '', updated_at = ?
                WHERE id = ?
                """,
                (display_name, at_enc, rt_enc, rt_enc, exp, proxy_id, now, existing["id"]),
            )
            aid = existing["id"]
        else:
            cur = conn.execute(
                """
                INSERT INTO colab_accounts (
                    email, display_name, access_token_enc, refresh_token_enc,
                    token_expires_at, proxy_id, owner_user_id, owner_username, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    email,
                    display_name,
                    at_enc,
                    rt_enc,
                    exp,
                    proxy_id,
                    data.get("owner_user_id"),
                    str(data.get("owner_username") or ""),
                    now,
                    now,
                ),
            )
            aid = cur.lastrowid
        pmap = _proxies_map_conn(conn)
        row = conn.execute("SELECT * FROM colab_accounts WHERE id = ?", (aid,)).fetchone()
        return _colab_account_row_to_dict(row, proxies_by_id=pmap)


def update_colab_account(account_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    for k in ("display_name", "token_expires_at", "current_balance", "consumption_rate_hourly", "assignments_count", "last_synced_at", "last_error"):
        if k in updates:
            fields.append(f"{k} = ?")
            values.append(updates[k])
    if "eligible_gpus" in updates and isinstance(updates["eligible_gpus"], list) and updates["eligible_gpus"]:
        fields.append("eligible_gpus_json = ?")
        values.append(json.dumps(updates["eligible_gpus"]))
    if "eligible_tpus" in updates and isinstance(updates["eligible_tpus"], list) and updates["eligible_tpus"]:
        fields.append("eligible_tpus_json = ?")
        values.append(json.dumps(updates["eligible_tpus"]))
    if "access_token" in updates and updates["access_token"]:
        fields.append("access_token_enc = ?")
        values.append(encrypt_secret(updates["access_token"]))
    if "refresh_token" in updates and updates["refresh_token"]:
        fields.append("refresh_token_enc = ?")
        values.append(encrypt_secret(updates["refresh_token"]))
    if updates.get("clear_proxy"):
        fields.append("proxy_id = NULL")
    elif "proxy_id" in updates:
        fields.append("proxy_id = ?")
        values.append(int(updates["proxy_id"]) if updates["proxy_id"] else None)
    if not fields:
        return get_colab_account(account_id)
    fields.append("updated_at = ?")
    values.append(_now())
    values.append(account_id)
    with db_session() as conn:
        conn.execute(f"UPDATE colab_accounts SET {', '.join(fields)} WHERE id = ?", values)
        pmap = _proxies_map_conn(conn)
        row = conn.execute("SELECT * FROM colab_accounts WHERE id = ?", (account_id,)).fetchone()
        return _colab_account_row_to_dict(row, proxies_by_id=pmap) if row else None


def delete_colab_account(account_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM colab_accounts WHERE id = ?", (account_id,))
        return cur.rowcount > 0


# ---------------- Servers ----------------

def _normalize_reminder_hours(raw: Any, default: Optional[List[float]] = None) -> List[float]:
    if raw is None:
        return list(default) if default is not None else [24]
    if isinstance(raw, bool):
        raise ValueError("expiry_reminder_hours 必须为数字列表或正数，不能为布尔值")
    if isinstance(raw, (int, float)):
        items: List[Any] = [raw]
    elif isinstance(raw, str):
        s = raw.strip()
        if not s:
            items = []
        elif s.startswith("["):
            try:
                parsed = json.loads(s)
                items = parsed if isinstance(parsed, list) else [parsed]
            except Exception as exc:
                raise ValueError(f"expiry_reminder_hours 格式无效: {raw}") from exc
        else:
            items = [x.strip() for x in s.split(",") if x.strip()]
    elif isinstance(raw, (list, tuple, set)):
        items = list(raw)
    else:
        raise ValueError(f"expiry_reminder_hours 必须为数字列表或单个正数，收到: {type(raw).__name__}")
    out = set()
    for h in items:
        if isinstance(h, bool):
            raise ValueError("expiry_reminder_hours 不能包含布尔值")
        try:
            v = float(h)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"expiry_reminder_hours 包含无效数值: {h}") from exc
        if v > 0:
            out.add(round(v, 2))
    return sorted(out, reverse=True)


def create_server(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    occ_cfg = data.get("occupancy_config")
    if occ_cfg is None:
        occ_cfg = get_default_occupancy_config(user_id=data.get("owner_user_id"))
    else:
        occ_cfg = OccupancyConfig(**occ_cfg).model_dump()
    if data.get("occupancy_enabled") is not None:
        occ_cfg["enabled"] = bool(data["occupancy_enabled"])

    proxy_id = data.get("proxy_id")
    use_proxy = bool(data.get("use_proxy")) or (proxy_id is not None)
    auth_type = "key" if str(data.get("auth_type") or "password").lower() == "key" else "password"
    pw_raw = data.get("password") or ""
    key_raw = (data.get("ssh_private_key") or "").strip()
    passphrase_raw = data.get("ssh_key_passphrase") or ""
    provider = "colab" if str(data.get("provider") or "ssh").lower() == "colab" else "ssh"
    colab_rt_tok = (data.get("colab_runtime_token") or "").strip()

    with db_session() as conn:
        max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), -1) AS m FROM servers").fetchone()["m"]
        cur = conn.execute(
            """
            INSERT INTO servers (
                name, host, port, username, password_enc, auth_type,
                ssh_private_key_enc, ssh_key_passphrase_enc, work_dir,
                max_concurrent_tasks, release_at, release_buffer_minutes,
                tags_json, notes, occupancy_config_json, sort_order,
                proxy_id, use_proxy, proxy_url,
                provider, colab_account_id, colab_endpoint, colab_accelerator,
                colab_high_mem, colab_runtime_url, colab_runtime_token_enc,
                colab_token_expires_at, colab_auto_stop_minutes,
                owner_user_id, owner_username, expiry_reminder_hours_json,
                idle_since, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["name"],
                data["host"],
                int(data.get("port", 22)),
                data["username"],
                encrypt_secret(pw_raw) if pw_raw else "",
                auth_type,
                encrypt_secret(key_raw) if key_raw else "",
                encrypt_secret(passphrase_raw) if passphrase_raw else "",
                data.get("work_dir", "~/clusterpilot_tasks"),
                int(data.get("max_concurrent_tasks", 2)),
                data.get("release_at"),
                int(data.get("release_buffer_minutes", 10)),
                json.dumps(data.get("tags", [])),
                data.get("notes", ""),
                json.dumps(occ_cfg),
                int(max_ord) + 1,
                int(proxy_id) if proxy_id is not None else None,
                1 if use_proxy else 0,
                (data.get("proxy_url") or "").strip(),
                provider,
                int(data["colab_account_id"]) if data.get("colab_account_id") else None,
                (data.get("colab_endpoint") or "").strip(),
                (data.get("colab_accelerator") or "").strip(),
                1 if data.get("colab_high_mem") else 0,
                (data.get("colab_runtime_url") or "").strip(),
                encrypt_secret(colab_rt_tok) if colab_rt_tok else "",
                data.get("colab_token_expires_at"),
                int(data.get("colab_auto_stop_minutes", 2)),
                data.get("owner_user_id"),
                str(data.get("owner_username") or ""),
                json.dumps(_normalize_reminder_hours(data.get("expiry_reminder_hours"), default=[24])),
                now,
                now,
                now,
            ),
        )
        server_id = cur.lastrowid
        pmap = _proxies_map_conn(conn)
        cmap = _colab_emails_map_conn(conn)
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
        return _server_row_to_dict(row, proxies_by_id=pmap, colab_emails_by_id=cmap)


def list_servers(include_password: bool = False) -> List[Dict[str, Any]]:
    with db_session() as conn:
        pmap = _proxies_map_conn(conn)
        cmap = _colab_emails_map_conn(conn)
        rows = conn.execute("SELECT * FROM servers ORDER BY sort_order ASC, id ASC").fetchall()
        return [_server_row_to_dict(r, include_password=include_password, proxies_by_id=pmap, colab_emails_by_id=cmap) for r in rows]


def reorder_servers(server_ids: List[int]) -> List[Dict[str, Any]]:
    now = _now()
    with db_session() as conn:
        for idx, sid in enumerate(server_ids):
            conn.execute(
                "UPDATE servers SET sort_order = ?, updated_at = ? WHERE id = ?",
                (idx, now, int(sid)),
            )
        pmap = _proxies_map_conn(conn)
        cmap = _colab_emails_map_conn(conn)
        rows = conn.execute("SELECT * FROM servers ORDER BY sort_order ASC, id ASC").fetchall()
        return [_server_row_to_dict(r, proxies_by_id=pmap, colab_emails_by_id=cmap) for r in rows]


def get_server(server_id: int, include_password: bool = False) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
        if not row:
            return None
        pmap = _proxies_map_conn(conn)
        cmap = _colab_emails_map_conn(conn)
        return _server_row_to_dict(row, include_password=include_password, proxies_by_id=pmap, colab_emails_by_id=cmap)


def update_server(server_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    mapping = {
        "name": "name",
        "host": "host",
        "port": "port",
        "username": "username",
        "work_dir": "work_dir",
        "max_concurrent_tasks": "max_concurrent_tasks",
        "release_buffer_minutes": "release_buffer_minutes",
        "notes": "notes",
        "status": "status",
        "last_heartbeat": "last_heartbeat",
        "last_error": "last_error",
        "occupancy_status": "occupancy_status",
        "occupancy_pid": "occupancy_pid",
        "occupancy_deployed_hash": "occupancy_deployed_hash",
        "occupancy_error": "occupancy_error",
        "env_status": "env_status",
        "env_message": "env_message",
        "ssh_fingerprint": "ssh_fingerprint",
        "proxy_url": "proxy_url",
        "idle_since": "idle_since",
        "colab_endpoint": "colab_endpoint",
        "colab_accelerator": "colab_accelerator",
        "colab_runtime_url": "colab_runtime_url",
        "colab_token_expires_at": "colab_token_expires_at",
        "colab_auto_stop_minutes": "colab_auto_stop_minutes",
        "expiry_notified_release_at": "expiry_notified_release_at",
        "owner_user_id": "owner_user_id",
        "owner_username": "owner_username",
    }
    for k, col in mapping.items():
        if k in updates:
            fields.append(f"{col} = ?")
            values.append(updates[k])

    if updates.get("clear_proxy"):
        fields.append("proxy_id = NULL")
        fields.append("use_proxy = 0")
        fields.append("proxy_url = ''")
    elif "proxy_id" in updates and updates["proxy_id"] is not None:
        fields.append("proxy_id = ?")
        values.append(int(updates["proxy_id"]))
        fields.append("use_proxy = 1")
    elif "use_proxy" in updates and updates["use_proxy"] is not None:
        fields.append("use_proxy = ?")
        values.append(1 if updates["use_proxy"] else 0)

    if updates.get("clear_release_at"):
        fields.append("release_at = NULL")
        fields.append("expiry_notified_hours_json = '[]'")
    elif "release_at" in updates:
        fields.append("release_at = ?")
        values.append(updates["release_at"])
        fields.append("expiry_notified_hours_json = '[]'")

    if "expiry_reminder_hours" in updates and updates["expiry_reminder_hours"] is not None:
        cleaned = _normalize_reminder_hours(updates["expiry_reminder_hours"], default=[])
        fields.append("expiry_reminder_hours_json = ?")
        values.append(json.dumps(cleaned))
    if "expiry_notified_hours" in updates and updates["expiry_notified_hours"] is not None:
        fields.append("expiry_notified_hours_json = ?")
        values.append(json.dumps(updates["expiry_notified_hours"]))

    if "auth_type" in updates and updates["auth_type"] in ("password", "key"):
        fields.append("auth_type = ?")
        values.append(updates["auth_type"])
    if "password" in updates and updates["password"]:
        fields.append("password_enc = ?")
        values.append(encrypt_secret(updates["password"]))
    if "ssh_private_key" in updates and (updates["ssh_private_key"] or "").strip():
        fields.append("ssh_private_key_enc = ?")
        values.append(encrypt_secret(updates["ssh_private_key"].strip()))
    if "colab_runtime_token" in updates:
        tok_v = (updates["colab_runtime_token"] or "").strip()
        fields.append("colab_runtime_token_enc = ?")
        values.append(encrypt_secret(tok_v) if tok_v else "")
    if "colab_high_mem" in updates:
        fields.append("colab_high_mem = ?")
        values.append(1 if updates["colab_high_mem"] else 0)
    if updates.get("clear_ssh_passphrase"):
        fields.append("ssh_key_passphrase_enc = ''")
    elif "ssh_key_passphrase" in updates and updates["ssh_key_passphrase"]:
        fields.append("ssh_key_passphrase_enc = ?")
        values.append(encrypt_secret(updates["ssh_key_passphrase"]))
    if "tags" in updates and updates["tags"] is not None:
        fields.append("tags_json = ?")
        values.append(json.dumps(updates["tags"]))
    if "last_metrics" in updates and updates["last_metrics"] is not None:
        fields.append("last_metrics_json = ?")
        values.append(json.dumps(updates["last_metrics"]))
    if "occupancy_config" in updates and updates["occupancy_config"] is not None:
        occ = OccupancyConfig(**updates["occupancy_config"]).model_dump()
        fields.append("occupancy_config_json = ?")
        values.append(json.dumps(occ))
    elif "occupancy_enabled" in updates and updates["occupancy_enabled"] is not None:
        cur_srv = get_server(server_id)
        occ = OccupancyConfig(**((cur_srv or {}).get("occupancy_config") or {})).model_dump()
        occ["enabled"] = bool(updates["occupancy_enabled"])
        fields.append("occupancy_config_json = ?")
        values.append(json.dumps(occ))

    if not fields:
        return get_server(server_id)

    fields.append("updated_at = ?")
    values.append(_now())
    values.append(server_id)

    with db_session() as conn:
        conn.execute(f"UPDATE servers SET {', '.join(fields)} WHERE id = ?", values)
        pmap = _proxies_map_conn(conn)
        row = conn.execute("SELECT * FROM servers WHERE id = ?", (server_id,)).fetchone()
        return _server_row_to_dict(row, proxies_by_id=pmap) if row else None


def delete_server(server_id: int) -> bool:
    with db_session() as conn:
        row = conn.execute("SELECT name FROM servers WHERE id = ?", (server_id,)).fetchone()
        if row and row["name"]:
            conn.execute(
                "UPDATE tasks SET assigned_server_name = ? WHERE (assigned_server_id = ? OR server_id = ?) AND (assigned_server_name IS NULL OR assigned_server_name = '')",
                (str(row["name"]), int(server_id), int(server_id)),
            )
        cur = conn.execute("DELETE FROM servers WHERE id = ?", (server_id,))
        return cur.rowcount > 0


# ---------------- Metric History ----------------

def record_metric_history(
    server_id: int,
    cpu_percent: float,
    mem_percent: float,
    gpu_util_avg: float,
    gpu_mem_percent: float,
) -> None:
    now = _now()
    cutoff = now - METRICS_RETENTION_HOURS * 3600
    with db_session() as conn:
        conn.execute(
            """
            INSERT INTO metric_history (server_id, ts, cpu_percent, mem_percent, gpu_util_avg, gpu_mem_percent)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (server_id, now, cpu_percent, mem_percent, gpu_util_avg, gpu_mem_percent),
        )
        conn.execute("DELETE FROM metric_history WHERE ts < ?", (cutoff,))


def get_metric_history(server_id: int, limit: int = 60) -> List[Dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT ts, cpu_percent, mem_percent, gpu_util_avg, gpu_mem_percent
            FROM metric_history
            WHERE server_id = ?
            ORDER BY ts DESC
            LIMIT ?
            """,
            (server_id, limit),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]


# ---------------- Tasks ----------------

def create_task(data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    initial_status = "queued" if data.get("auto_start", True) else "pending"
    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (
                name, command, assign_mode, server_id, assigned_server_id,
                colab_account_id, colab_accelerator, colab_high_mem, colab_auto_stop_minutes,
                gpu_count, min_gpu_mem_mb, gpu_indices, cpu_cores,
                estimated_duration_minutes, priority,
                env_vars_json, upload_filename, upload_path, status, notes,
                created_by_user_id, created_by_username,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                data["name"],
                data["command"],
                data.get("assign_mode", "auto"),
                data.get("server_id"),
                None,
                int(data["colab_account_id"]) if data.get("colab_account_id") else None,
                (data.get("colab_accelerator") or "").upper().strip(),
                1 if data.get("colab_high_mem") else 0,
                int(data.get("colab_auto_stop_minutes", 15)),
                int(data.get("gpu_count", 1)),
                int(data.get("min_gpu_mem_mb", 0)),
                data.get("gpu_indices", ""),
                int(data.get("cpu_cores", 1)),
                int(data.get("estimated_duration_minutes", 60)),
                int(data.get("priority", 5)),
                json.dumps(data.get("env_vars", {})),
                data.get("upload_filename", ""),
                data.get("upload_path", ""),
                initial_status,
                data.get("notes", ""),
                data.get("created_by_user_id"),
                data.get("created_by_username", ""),
                now,
                now,
            ),
        )
        task_id = cur.lastrowid
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_row_to_dict(row)


def list_tasks(
    status: Optional[str] = None,
    server_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    clauses: List[str] = []
    params: List[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if server_id is not None:
        clauses.append("(assigned_server_id = ? OR server_id = ?)")
        params.extend([server_id, server_id])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with db_session() as conn:
        rows = conn.execute(
            f"SELECT * FROM tasks {where} ORDER BY priority DESC, id DESC",
            params,
        ).fetchall()
        return [_task_row_to_dict(r) for r in rows]


def get_task(task_id: int) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_row_to_dict(row) if row else None


def update_task(task_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    direct = [
        "name",
        "command",
        "assign_mode",
        "server_id",
        "assigned_server_id",
        "assigned_server_name",
        "gpu_count",
        "min_gpu_mem_mb",
        "gpu_indices",
        "allocated_gpus",
        "cpu_cores",
        "estimated_duration_minutes",
        "priority",
        "upload_filename",
        "upload_path",
        "remote_dir",
        "status",
        "pid",
        "pgid",
        "exit_code",
        "error_message",
        "notes",
        "started_at",
        "finished_at",
        "consumed_cu",
    ]
    for col in direct:
        if col in updates:
            fields.append(f"{col} = ?")
            values.append(updates[col])
    if "env_vars" in updates and updates["env_vars"] is not None:
        fields.append("env_vars_json = ?")
        values.append(json.dumps(updates["env_vars"]))
    if "resource_usage" in updates and updates["resource_usage"] is not None:
        fields.append("resource_usage_json = ?")
        values.append(json.dumps(updates["resource_usage"]))

    if not fields:
        return get_task(task_id)

    fields.append("updated_at = ?")
    values.append(_now())
    values.append(task_id)

    with db_session() as conn:
        conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", values)
        row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
        return _task_row_to_dict(row) if row else None


def delete_task(task_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
        return cur.rowcount > 0


def count_active_tasks_on_server(server_id: int) -> int:
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM tasks
            WHERE assigned_server_id = ?
              AND status IN ('uploading', 'running', 'paused')
            """,
            (server_id,),
        ).fetchone()
        return int(row["cnt"]) if row else 0


def get_allocated_gpus_on_server(server_id: int) -> List[int]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT allocated_gpus FROM tasks
            WHERE assigned_server_id = ?
              AND status IN ('uploading', 'running', 'paused')
              AND allocated_gpus != ''
            """,
            (server_id,),
        ).fetchall()
    used: List[int] = []
    for r in rows:
        for tok in str(r["allocated_gpus"]).split(","):
            tok = tok.strip()
            if tok.isdigit():
                used.append(int(tok))
    return used


def get_allocated_cpu_cores_on_server(server_id: int) -> int:
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(cpu_cores), 0) AS cores FROM tasks
            WHERE assigned_server_id = ?
              AND status IN ('uploading', 'running', 'paused')
            """,
            (server_id,),
        ).fetchone()
        return int(row["cores"]) if row else 0


def list_active_tasks_on_server(server_id: int) -> List[Dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE assigned_server_id = ?
              AND status IN ('uploading', 'running', 'paused')
            ORDER BY id ASC
            """,
            (server_id,),
        ).fetchall()
        return [_task_row_to_dict(r) for r in rows]


def list_server_task_history(server_id: int, limit: int = 80) -> List[Dict[str, Any]]:
    with db_session() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tasks
            WHERE assigned_server_id = ? OR (assign_mode = 'manual' AND server_id = ?)
            ORDER BY COALESCE(started_at, created_at) DESC, id DESC
            LIMIT ?
            """,
            (server_id, server_id, max(1, min(limit, 300))),
        ).fetchall()
        return [_task_row_to_dict(r) for r in rows]


def reorder_queued_tasks(task_ids: List[int]) -> None:
    now = _now()
    with db_session() as conn:
        for idx, tid in enumerate(task_ids):
            conn.execute(
                "UPDATE tasks SET queue_order = ?, updated_at = ? WHERE id = ? AND status = 'queued'",
                (idx + 1, now, int(tid)),
            )


# ---------------- Resource Groups & Access Control ----------------

def list_resource_groups() -> List[Dict[str, Any]]:
    with db_session() as conn:
        groups = conn.execute("SELECT * FROM resource_groups ORDER BY id ASC").fetchall()
        members = conn.execute(
            """
            SELECT m.group_id, u.id AS user_id, u.username, u.display_name, u.role
            FROM resource_group_members m
            JOIN users u ON u.id = m.user_id
            ORDER BY u.id ASC
            """
        ).fetchall()
        res_rows = conn.execute(
            "SELECT group_id, resource_type, resource_id FROM resource_group_resources ORDER BY resource_type, resource_id"
        ).fetchall()

    mem_by_g: Dict[int, List[Dict[str, Any]]] = {}
    for m in members:
        mem_by_g.setdefault(int(m["group_id"]), []).append({
            "id": m["user_id"],
            "username": m["username"],
            "display_name": m["display_name"] or m["username"],
            "role": m["role"],
        })
    srv_by_g: Dict[int, List[int]] = {}
    colab_by_g: Dict[int, List[int]] = {}
    for r in res_rows:
        gid = int(r["group_id"])
        if r["resource_type"] == "server":
            srv_by_g.setdefault(gid, []).append(int(r["resource_id"]))
        elif r["resource_type"] == "colab":
            colab_by_g.setdefault(gid, []).append(int(r["resource_id"]))

    out = []
    for g in groups:
        gid = int(g["id"])
        m_list = mem_by_g.get(gid, [])
        out.append({
            "id": gid,
            "name": g["name"],
            "description": g["description"],
            "member_ids": [m["id"] for m in m_list],
            "members": m_list,
            "server_ids": srv_by_g.get(gid, []),
            "colab_account_ids": colab_by_g.get(gid, []),
            "created_by_user_id": g["created_by_user_id"],
            "created_at": g["created_at"],
            "updated_at": g["updated_at"],
        })
    return out


def create_resource_group(
    name: str,
    description: str = "",
    member_ids: Optional[List[int]] = None,
    server_ids: Optional[List[int]] = None,
    colab_account_ids: Optional[List[int]] = None,
    created_by_user_id: Optional[int] = None,
) -> Dict[str, Any]:
    now = _now()
    with db_session() as conn:
        cur = conn.execute(
            "INSERT INTO resource_groups (name, description, created_by_user_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            (name.strip(), (description or "").strip(), created_by_user_id, now, now),
        )
        gid = int(cur.lastrowid)
        for uid in set(member_ids or []):
            conn.execute("INSERT OR IGNORE INTO resource_group_members (group_id, user_id) VALUES (?, ?)", (gid, int(uid)))
        for sid in set(server_ids or []):
            conn.execute("INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'server', ?)", (gid, int(sid)))
        for cid in set(colab_account_ids or []):
            conn.execute("INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'colab', ?)", (gid, int(cid)))
    return next(g for g in list_resource_groups() if g["id"] == gid)


def update_resource_group(group_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    now = _now()
    with db_session() as conn:
        existing = conn.execute("SELECT id FROM resource_groups WHERE id = ?", (group_id,)).fetchone()
        if not existing:
            return None
        if "name" in updates and updates["name"]:
            conn.execute("UPDATE resource_groups SET name = ?, updated_at = ? WHERE id = ?", (updates["name"].strip(), now, group_id))
        if "description" in updates and updates["description"] is not None:
            conn.execute("UPDATE resource_groups SET description = ?, updated_at = ? WHERE id = ?", (str(updates["description"]).strip(), now, group_id))
        if "member_ids" in updates and updates["member_ids"] is not None:
            conn.execute("DELETE FROM resource_group_members WHERE group_id = ?", (group_id,))
            for uid in set(updates["member_ids"]):
                conn.execute("INSERT OR IGNORE INTO resource_group_members (group_id, user_id) VALUES (?, ?)", (group_id, int(uid)))
        if "server_ids" in updates and updates["server_ids"] is not None:
            conn.execute("DELETE FROM resource_group_resources WHERE group_id = ? AND resource_type = 'server'", (group_id,))
            for sid in set(updates["server_ids"]):
                conn.execute("INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'server', ?)", (group_id, int(sid)))
        if "colab_account_ids" in updates and updates["colab_account_ids"] is not None:
            conn.execute("DELETE FROM resource_group_resources WHERE group_id = ? AND resource_type = 'colab'", (group_id,))
            for cid in set(updates["colab_account_ids"]):
                conn.execute("INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'colab', ?)", (group_id, int(cid)))
    return next((g for g in list_resource_groups() if g["id"] == group_id), None)


def delete_resource_group(group_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute("DELETE FROM resource_groups WHERE id = ?", (group_id,))
        return cur.rowcount > 0


def set_resource_groups_for_resource(resource_type: str, resource_id: int, group_ids: List[int]) -> None:
    with db_session() as conn:
        conn.execute(
            "DELETE FROM resource_group_resources WHERE resource_type = ? AND resource_id = ?",
            (resource_type, int(resource_id)),
        )
        for gid in set(group_ids):
            conn.execute(
                "INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, ?, ?)",
                (int(gid), resource_type, int(resource_id)),
            )


def get_user_group_ids(user_id: int) -> List[int]:
    with db_session() as conn:
        rows = conn.execute("SELECT group_id FROM resource_group_members WHERE user_id = ?", (int(user_id),)).fetchall()
        return [int(r["group_id"]) for r in rows]


def set_user_groups(user_id: int, group_ids: List[int]) -> None:
    with db_session() as conn:
        conn.execute("DELETE FROM resource_group_members WHERE user_id = ?", (int(user_id),))
        for gid in set(group_ids):
            conn.execute(
                "INSERT OR IGNORE INTO resource_group_members (group_id, user_id) VALUES (?, ?)",
                (int(gid), int(user_id)),
            )


def set_server_groups(server_id: int, group_ids: List[int]) -> None:
    with db_session() as conn:
        conn.execute(
            "DELETE FROM resource_group_resources WHERE resource_type = 'server' AND resource_id = ?",
            (int(server_id),),
        )
        for gid in set(group_ids or []):
            conn.execute(
                "INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'server', ?)",
                (int(gid), int(server_id)),
            )


def set_colab_account_groups(account_id: int, group_ids: List[int]) -> None:
    with db_session() as conn:
        conn.execute(
            "DELETE FROM resource_group_resources WHERE resource_type = 'colab' AND resource_id = ?",
            (int(account_id),),
        )
        for gid in set(group_ids or []):
            conn.execute(
                "INSERT OR IGNORE INTO resource_group_resources (group_id, resource_type, resource_id) VALUES (?, 'colab', ?)",
                (int(gid), int(account_id)),
            )


def update_colab_account_meta(account_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    if "proxy_id" in updates:
        fields.append("proxy_id = ?")
        values.append(int(updates["proxy_id"]) if updates["proxy_id"] else None)
    if "owner_user_id" in updates:
        fields.append("owner_user_id = ?")
        values.append(int(updates["owner_user_id"]) if updates["owner_user_id"] else None)
    if "owner_username" in updates:
        fields.append("owner_username = ?")
        values.append(str(updates["owner_username"] or ""))
    if not fields:
        return get_colab_account(account_id)
    fields.append("updated_at = ?")
    values.append(time.time())
    values.append(int(account_id))
    with db_session() as conn:
        conn.execute(f"UPDATE colab_accounts SET {', '.join(fields)} WHERE id = ?", values)
    return get_colab_account(account_id)


def get_visible_server_ids_for_user(user: Dict[str, Any]) -> Optional[set]:
    """Return None for admin (all visible), or a set of server IDs owned by user, in user's resource groups (non-Colab), or running user's own Colab tasks."""
    if not user or user.get("role") == "admin":
        return None
    uid = int(user["id"])
    with db_session() as conn:
        owned = conn.execute("SELECT id FROM servers WHERE owner_user_id = ?", (uid,)).fetchall()
        grouped = conn.execute(
            """
            SELECT DISTINCT r.resource_id AS id
            FROM resource_group_resources r
            JOIN resource_group_members m ON m.group_id = r.group_id
            JOIN servers s ON s.id = r.resource_id
            WHERE m.user_id = ? AND r.resource_type = 'server' AND COALESCE(s.provider, 'ssh') != 'colab'
            """,
            (uid,),
        ).fetchall()
        task_colab_srvs = conn.execute(
            """
            SELECT DISTINCT s.id AS id
            FROM servers s
            JOIN tasks t ON (t.assigned_server_id = s.id OR t.server_id = s.id)
            WHERE s.provider = 'colab' AND t.created_by_user_id = ?
            """,
            (uid,),
        ).fetchall()
    return {int(r["id"]) for r in owned} | {int(r["id"]) for r in grouped} | {int(r["id"]) for r in task_colab_srvs}


def get_visible_colab_account_ids_for_user(user: Dict[str, Any]) -> Optional[set]:
    """Return None for admin (all visible), or a set of colab_account IDs owned by user or in user's resource groups."""
    if not user or user.get("role") == "admin":
        return None
    uid = int(user["id"])
    with db_session() as conn:
        owned = conn.execute("SELECT id FROM colab_accounts WHERE owner_user_id = ?", (uid,)).fetchall()
        grouped = conn.execute(
            """
            SELECT DISTINCT r.resource_id AS id
            FROM resource_group_resources r
            JOIN resource_group_members m ON m.group_id = r.group_id
            WHERE m.user_id = ? AND r.resource_type = 'colab'
            """,
            (uid,),
        ).fetchall()
    return {int(r["id"]) for r in owned} | {int(r["id"]) for r in grouped}


def can_manage_server(user: Dict[str, Any], server: Dict[str, Any]) -> bool:
    if not user or not server:
        return False
    if user.get("role") == "admin":
        return True
    return server.get("owner_user_id") is not None and int(server["owner_user_id"]) == int(user["id"])


def can_manage_colab_account(user: Dict[str, Any], account: Dict[str, Any]) -> bool:
    if not user or not account:
        return False
    if user.get("role") == "admin":
        return True
    return account.get("owner_user_id") is not None and int(account["owner_user_id"]) == int(user["id"])


# ---------------- SMTP Notification Settings ----------------

def get_smtp_config(include_password: bool = False) -> Dict[str, Any]:
    raw = get_setting("smtp_config", {}) or {}
    pw_enc = raw.get("password_enc") or ""
    cfg: Dict[str, Any] = {
        "enabled": bool(raw.get("enabled", False)),
        "host": str(raw.get("host") or ""),
        "port": int(raw.get("port") or 465),
        "use_ssl": bool(raw.get("use_ssl", True)),
        "use_tls": bool(raw.get("use_tls", False)),
        "username": str(raw.get("username") or ""),
        "from_email": str(raw.get("from_email") or ""),
        "from_name": str(raw.get("from_name") or "ClusterPilot"),
        "has_password": bool(pw_enc),
    }
    if include_password:
        cfg["password"] = decrypt_secret(pw_enc) if pw_enc else ""
    return cfg


def set_smtp_config(data: Dict[str, Any]) -> Dict[str, Any]:
    existing = get_setting("smtp_config", {}) or {}
    pw_enc = existing.get("password_enc") or ""
    if data.get("password"):
        pw_enc = encrypt_secret(str(data["password"]))
    elif data.get("clear_password"):
        pw_enc = ""
    stored = {
        "enabled": bool(data.get("enabled", existing.get("enabled", False))),
        "host": str(data.get("host", existing.get("host", ""))).strip(),
        "port": int(data.get("port", existing.get("port", 465)) or 465),
        "use_ssl": bool(data.get("use_ssl", existing.get("use_ssl", True))),
        "use_tls": bool(data.get("use_tls", existing.get("use_tls", False))),
        "username": str(data.get("username", existing.get("username", ""))).strip(),
        "from_email": str(data.get("from_email", existing.get("from_email", ""))).strip(),
        "from_name": str(data.get("from_name", existing.get("from_name", "ClusterPilot"))).strip(),
        "password_enc": pw_enc,
    }
    set_setting("smtp_config", stored)
    return get_smtp_config(include_password=False)


# ---------------- LLM Provider Keys (Strictly Per-User, Non-Shareable) ----------------

def _mask_llm_key(raw_key: str) -> str:
    s = (raw_key or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "****"
    return f"{s[:6]}...{s[-4:]}"


def _generate_llm_relay_token() -> tuple[str, str, str, str]:
    raw = "cp_llm_" + secrets.token_urlsafe(28)
    return raw, encrypt_secret(raw), hash_token(raw), raw[:14] + "..."


def _clean_llm_models_list(raw: Any) -> List[str]:
    if not isinstance(raw, list):
        return []
    seen = set()
    cleaned: List[str] = []
    for item in raw:
        s = str(item or "").strip()
        if s and s not in seen:
            seen.add(s)
            cleaned.append(s)
    return cleaned


def _llm_key_row_to_dict(
    row: sqlite3.Row,
    proxies_by_id: Optional[Dict[int, Dict[str, Any]]] = None,
    include_secrets: bool = False,
    include_relay_token: bool = True,
) -> Dict[str, Any]:
    keys = row.keys()
    proxy_id = row["proxy_id"]
    proxy_name = ""
    proxy_url = ""
    proxy_username = ""
    proxy_password = ""
    if proxy_id and proxies_by_id and int(proxy_id) in proxies_by_id:
        px = proxies_by_id[int(proxy_id)]
        proxy_name = px.get("name", "")
        proxy_url = px.get("url", "")
        proxy_username = px.get("username", "")
        if include_secrets and px.get("password_enc"):
            proxy_password = decrypt_secret(px["password_enc"])

    available_models = _clean_llm_models_list(_loads(row["models_json"], [])) if "models_json" in keys else []
    models_synced_at = row["models_synced_at"] if "models_synced_at" in keys else None

    data: Dict[str, Any] = {
        "id": row["id"],
        "owner_user_id": row["owner_user_id"],
        "provider": row["provider"],
        "name": row["name"],
        "base_url": row["base_url"],
        "api_format": row["api_format"],
        "api_key_masked": row["api_key_masked"],
        "relay_token_prefix": row["relay_token_prefix"],
        "default_model": row["default_model"],
        "available_models": available_models,
        "models_synced_at": models_synced_at,
        "proxy_id": proxy_id,
        "proxy_name": proxy_name,
        "proxy_url": proxy_url,
        "use_proxy": bool(proxy_id and proxy_url),
        "is_active": bool(row["is_active"]),
        "request_count": int(row["request_count"] or 0),
        "last_used_at": row["last_used_at"],
        "last_error": row["last_error"] or "",
        "notes": row["notes"] or "",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_relay_token:
        data["relay_token"] = decrypt_secret(row["relay_token_enc"]) if row["relay_token_enc"] else ""
    if include_secrets:
        data["api_key"] = decrypt_secret(row["api_key_enc"]) if row["api_key_enc"] else ""
        data["proxy_username"] = proxy_username
        data["proxy_password"] = proxy_password
    return data


def list_llm_keys(owner_user_id: int, include_relay_token: bool = True) -> List[Dict[str, Any]]:
    with db_session() as conn:
        proxies_map = _proxies_map_conn(conn)
        rows = conn.execute(
            "SELECT * FROM llm_keys WHERE owner_user_id = ? ORDER BY id DESC",
            (int(owner_user_id),),
        ).fetchall()
        return [
            _llm_key_row_to_dict(r, proxies_by_id=proxies_map, include_secrets=False, include_relay_token=include_relay_token)
            for r in rows
        ]


def get_llm_key(
    key_id: int,
    owner_user_id: int,
    include_secrets: bool = False,
    include_relay_token: bool = True,
) -> Optional[Dict[str, Any]]:
    with db_session() as conn:
        proxies_map = _proxies_map_conn(conn)
        row = conn.execute(
            "SELECT * FROM llm_keys WHERE id = ? AND owner_user_id = ?",
            (int(key_id), int(owner_user_id)),
        ).fetchone()
        if not row:
            return None
        return _llm_key_row_to_dict(
            row,
            proxies_by_id=proxies_map,
            include_secrets=include_secrets,
            include_relay_token=include_relay_token,
        )


def create_llm_key(owner_user_id: int, data: Dict[str, Any]) -> Dict[str, Any]:
    now = _now()
    raw_api_key = str(data["api_key"]).strip()
    api_key_enc = encrypt_secret(raw_api_key)
    api_key_masked = _mask_llm_key(raw_api_key)
    _, relay_enc, relay_hash, relay_prefix = _generate_llm_relay_token()
    proxy_id = data.get("proxy_id")
    if proxy_id is not None:
        proxy_id = int(proxy_id)
    models = _clean_llm_models_list(data.get("available_models"))
    models_synced_at = now if models else None

    with db_session() as conn:
        cur = conn.execute(
            """
            INSERT INTO llm_keys (
                owner_user_id, provider, name, base_url, api_format,
                api_key_enc, api_key_masked,
                relay_token_enc, relay_token_hash, relay_token_prefix,
                default_model, models_json, models_synced_at,
                proxy_id, is_active, notes, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(owner_user_id),
                str(data["provider"]).strip().lower(),
                str(data["name"]).strip(),
                str(data["base_url"]).strip().rstrip("/"),
                str(data.get("api_format") or "openai").strip().lower(),
                api_key_enc,
                api_key_masked,
                relay_enc,
                relay_hash,
                relay_prefix,
                str(data.get("default_model") or "").strip(),
                json.dumps(models, ensure_ascii=False),
                models_synced_at,
                proxy_id,
                1 if data.get("is_active", True) else 0,
                str(data.get("notes") or "").strip(),
                now,
                now,
            ),
        )
        proxies_map = _proxies_map_conn(conn)
        row = conn.execute("SELECT * FROM llm_keys WHERE id = ?", (cur.lastrowid,)).fetchone()
        return _llm_key_row_to_dict(row, proxies_by_id=proxies_map, include_secrets=False, include_relay_token=True)


def update_llm_key(key_id: int, owner_user_id: int, updates: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    fields: List[str] = []
    values: List[Any] = []
    for col in ("provider", "name", "base_url", "api_format", "default_model", "notes"):
        if col in updates and updates[col] is not None:
            val = str(updates[col]).strip()
            if col == "base_url":
                val = val.rstrip("/")
            elif col in ("provider", "api_format"):
                val = val.lower()
            fields.append(f"{col} = ?")
            values.append(val)

    if updates.get("api_key"):
        raw_api_key = str(updates["api_key"]).strip()
        if raw_api_key:
            fields.append("api_key_enc = ?")
            values.append(encrypt_secret(raw_api_key))
            fields.append("api_key_masked = ?")
            values.append(_mask_llm_key(raw_api_key))

    if updates.get("clear_proxy"):
        fields.append("proxy_id = NULL")
    elif "proxy_id" in updates:
        pid = updates["proxy_id"]
        if pid is None:
            fields.append("proxy_id = NULL")
        else:
            fields.append("proxy_id = ?")
            values.append(int(pid))

    if "is_active" in updates and updates["is_active"] is not None:
        fields.append("is_active = ?")
        values.append(1 if updates["is_active"] else 0)

    if updates.get("rotate_relay_token"):
        _, relay_enc, relay_hash, relay_prefix = _generate_llm_relay_token()
        fields.append("relay_token_enc = ?")
        values.append(relay_enc)
        fields.append("relay_token_hash = ?")
        values.append(relay_hash)
        fields.append("relay_token_prefix = ?")
        values.append(relay_prefix)

    if "available_models" in updates and updates["available_models"] is not None:
        models = _clean_llm_models_list(updates["available_models"])
        fields.append("models_json = ?")
        values.append(json.dumps(models, ensure_ascii=False))
        fields.append("models_synced_at = ?")
        values.append(_now())

    if not fields:
        return get_llm_key(key_id, owner_user_id)

    fields.append("updated_at = ?")
    values.append(_now())
    values.extend([int(key_id), int(owner_user_id)])

    with db_session() as conn:
        cur = conn.execute(
            f"UPDATE llm_keys SET {', '.join(fields)} WHERE id = ? AND owner_user_id = ?",
            values,
        )
        if cur.rowcount == 0:
            return None
        proxies_map = _proxies_map_conn(conn)
        row = conn.execute(
            "SELECT * FROM llm_keys WHERE id = ? AND owner_user_id = ?",
            (int(key_id), int(owner_user_id)),
        ).fetchone()
        return _llm_key_row_to_dict(row, proxies_by_id=proxies_map, include_secrets=False, include_relay_token=True) if row else None


def delete_llm_key(key_id: int, owner_user_id: int) -> bool:
    with db_session() as conn:
        cur = conn.execute(
            "DELETE FROM llm_keys WHERE id = ? AND owner_user_id = ?",
            (int(key_id), int(owner_user_id)),
        )
        return cur.rowcount > 0


def resolve_llm_key_by_relay_token(raw_token: str) -> Optional[Dict[str, Any]]:
    tok = (raw_token or "").strip()
    if not tok:
        return None
    th = hash_token(tok)
    with db_session() as conn:
        row = conn.execute(
            """
            SELECT k.*
            FROM llm_keys k
            JOIN users u ON u.id = k.owner_user_id
            WHERE k.relay_token_hash = ? AND k.is_active = 1 AND u.is_active = 1
            """,
            (th,),
        ).fetchone()
        if not row:
            return None
        proxies_map = _proxies_map_conn(conn)
        return _llm_key_row_to_dict(
            row,
            proxies_by_id=proxies_map,
            include_secrets=True,
            include_relay_token=False,
        )


def touch_llm_key_usage(key_id: int, error: str = "") -> None:
    with db_session() as conn:
        conn.execute(
            """
            UPDATE llm_keys
            SET request_count = request_count + 1,
                last_used_at = ?,
                last_error = ?
            WHERE id = ?
            """,
            (_now(), (error or "")[:500], int(key_id)),
        )


def touch_llm_key_test(key_id: int, error: str = "") -> None:
    with db_session() as conn:
        conn.execute(
            "UPDATE llm_keys SET last_error = ?, updated_at = ? WHERE id = ?",
            ((error or "")[:500], _now(), int(key_id)),
        )


def save_llm_key_models(key_id: int, owner_user_id: int, models: List[str]) -> Optional[Dict[str, Any]]:
    cleaned = _clean_llm_models_list(models)
    now = _now()
    with db_session() as conn:
        cur = conn.execute(
            """
            UPDATE llm_keys
            SET models_json = ?, models_synced_at = ?, last_error = '', updated_at = ?
            WHERE id = ? AND owner_user_id = ?
            """,
            (json.dumps(cleaned, ensure_ascii=False), now, now, int(key_id), int(owner_user_id)),
        )
        if cur.rowcount == 0:
            return None
        proxies_map = _proxies_map_conn(conn)
        row = conn.execute(
            "SELECT * FROM llm_keys WHERE id = ? AND owner_user_id = ?",
            (int(key_id), int(owner_user_id)),
        ).fetchone()
        return _llm_key_row_to_dict(row, proxies_by_id=proxies_map, include_secrets=False, include_relay_token=True) if row else None
