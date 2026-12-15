from __future__ import annotations

import logging
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from typing import List, Tuple

from app import database as db

logger = logging.getLogger("clusterpilot.mailer")


def send_email(to_emails: List[str], subject: str, body: str) -> Tuple[bool, str]:
    """Send an email using the admin-configured SMTP settings."""
    try:
        recipients = sorted({e.strip() for e in (to_emails or []) if e and "@" in e})
        if not recipients:
            return False, "没有有效的收件人邮箱"
        cfg = db.get_smtp_config(include_password=True)
        if not cfg.get("host"):
            return False, "SMTP 服务器地址未配置"

        msg = EmailMessage()
        from_email = (cfg.get("from_email") or cfg.get("username") or "clusterpilot@localhost").strip()
        from_name = (cfg.get("from_name") or "").strip()
        msg["From"] = formataddr((from_name, from_email)) if from_name else from_email
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.set_content(body)

        host = str(cfg["host"]).strip()
        port = int(cfg.get("port") or 465)
        username = (cfg.get("username") or "").strip()
        password = cfg.get("password") or ""
        use_ssl = bool(cfg.get("use_ssl", True))
        use_tls = bool(cfg.get("use_tls", False))

        if use_ssl:
            with smtplib.SMTP_SSL(host, port, timeout=15) as smtp:
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                smtp.ehlo()
                if use_tls:
                    smtp.starttls()
                    smtp.ehlo()
                if username and password:
                    smtp.login(username, password)
                smtp.send_message(msg)
        return True, f"已发送至 {', '.join(recipients)}"
    except Exception as exc:
        logger.warning("SMTP send failed: %s", exc)
        return False, f"SMTP 发送失败: {exc}"


def _fmt_remaining(sec: int) -> str:
    h = sec // 3600
    m = (sec % 3600) // 60
    return f"{h} 小时 {m} 分钟" if h > 0 else f"{max(1, m)} 分钟"


def check_and_notify_expiring_servers() -> int:
    """Send a one-time expiry reminder email for any server with <24h remaining."""
    cfg = db.get_smtp_config(include_password=False)
    if not cfg.get("enabled") or not cfg.get("host"):
        return 0

    users = db.list_users()
    users_by_id = {int(u["id"]): u for u in users}
    admin_emails = [u["email"] for u in users if u.get("role") == "admin" and u.get("is_active") and u.get("email")]

    sent_count = 0
    for srv in db.list_servers():
        if not srv.get("is_expiring_soon"):
            continue
        release_at = srv.get("release_at")
        notified_at = srv.get("expiry_notified_release_at")
        if release_at is None:
            continue
        if notified_at is not None and abs(float(notified_at) - float(release_at)) < 60:
            continue

        recipients = list(admin_emails)
        owner_id = srv.get("owner_user_id")
        if owner_id and int(owner_id) in users_by_id:
            oe = users_by_id[int(owner_id)].get("email") or ""
            if oe:
                recipients.append(oe)
        recipients = sorted({e.strip() for e in recipients if e and "@" in e})
        if not recipients:
            continue

        rem_str = _fmt_remaining(int(srv.get("remaining_seconds") or 0))
        rel_dt = datetime.fromtimestamp(float(release_at)).strftime("%Y-%m-%d %H:%M:%S")
        subject = f"[ClusterPilot] 客机即将到期提醒：{srv['name']}（剩余 {rem_str}）"
        body = (
            f"您好，\n\n"
            f"ClusterPilot 检测到以下算力节点将在 24 小时内到期释放：\n\n"
            f"  节点名称：{srv['name']}\n"
            f"  连接地址：{srv['username']}@{srv['host']}:{srv['port']}\n"
            f"  剩余时间：{rem_str}\n"
            f"  到期时间：{rel_dt}\n"
            f"  当前状态：{srv['status']}\n\n"
            f"请及时备份训练产物、续期或调整任务调度。\n"
        )
        ok, _ = send_email(recipients, subject, body)
        if ok:
            db.update_server(int(srv["id"]), {"expiry_notified_release_at": float(release_at)})
            sent_count += 1
    return sent_count
