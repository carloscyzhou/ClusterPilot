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
    """Send countdown expiry reminder emails based on each server's configured reminder thresholds (in hours)."""
    cfg = db.get_smtp_config(include_password=False)
    if not cfg.get("enabled") or not cfg.get("host"):
        return 0

    users = db.list_users()
    users_by_id = {int(u["id"]): u for u in users}
    admin_emails = [u["email"] for u in users if u.get("role") == "admin" and u.get("is_active") and u.get("email")]

    sent_count = 0
    for srv in db.list_servers():
        release_at = srv.get("release_at")
        rem_sec = srv.get("remaining_seconds")
        if release_at is None or rem_sec is None or rem_sec <= 0:
            continue
        thresholds = srv.get("expiry_reminder_hours")
        if thresholds is None:
            thresholds = [24]
        thresholds = sorted({round(float(h), 2) for h in thresholds if float(h) > 0}, reverse=True)
        if not thresholds:
            continue

        notified_at = srv.get("expiry_notified_release_at")
        notified_hours = list(srv.get("expiry_notified_hours") or [])
        if notified_at is not None and abs(float(notified_at) - float(release_at)) >= 60:
            notified_hours = []

        due_thresholds = [h for h in thresholds if rem_sec <= h * 3600 and h not in notified_hours]
        if not due_thresholds:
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

        rem_str = _fmt_remaining(int(rem_sec))
        rel_dt = datetime.fromtimestamp(float(release_at)).strftime("%Y-%m-%d %H:%M:%S")
        # Pick the tightest triggered threshold for the subject, mark all due thresholds as notified
        trigger_h = min(due_thresholds)
        h_label = f"{int(trigger_h)}" if float(trigger_h).is_integer() else f"{trigger_h}"
        subject = f"[ClusterPilot] 客机到期倒计时提醒（不足 {h_label} 小时）：{srv['name']}（剩余 {rem_str}）"
        body = (
            f"您好，\n\n"
            f"ClusterPilot 检测到以下算力节点距离到期释放已不足 {h_label} 小时：\n\n"
            f"  节点名称：{srv['name']}\n"
            f"  连接地址：{srv['username']}@{srv['host']}:{srv['port']}\n"
            f"  剩余时间：{rem_str}\n"
            f"  到期时间：{rel_dt}\n"
            f"  当前状态：{srv['status']}\n\n"
            f"请及时备份训练产物、续期或调整任务调度。\n"
        )
        ok, _ = send_email(recipients, subject, body)
        if ok:
            new_notified = sorted(set(notified_hours + due_thresholds), reverse=True)
            db.update_server(
                int(srv["id"]),
                {
                    "expiry_notified_release_at": float(release_at),
                    "expiry_notified_hours": new_notified,
                },
            )
            sent_count += 1
    return sent_count
