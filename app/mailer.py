from __future__ import annotations

import logging
import smtplib
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from html import escape as _h
from typing import List, Optional, Tuple

from app import database as db

logger = logging.getLogger("clusterpilot.mailer")


def _build_email_html(
    badge_text: str,
    badge_color: str,
    title: str,
    subtitle: str,
    rows: List[Tuple[str, str]],
    footer_note: str,
) -> str:
    rows_html = "".join(
        f"""
        <tr>
          <td style="padding:10px 14px;color:#64748b;font-size:13px;width:110px;border-bottom:1px solid #e2e8f0;white-space:nowrap;">{_h(k)}</td>
          <td style="padding:10px 14px;color:#0f172a;font-size:13px;font-weight:600;border-bottom:1px solid #e2e8f0;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;">{_h(v)}</td>
        </tr>
        """
        for k, v in rows
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8" /></head>
<body style="margin:0;padding:24px 12px;background:#f1f5f9;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:560px;margin:0 auto;background:#ffffff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;box-shadow:0 4px 18px rgba(15,23,42,0.06);">
    <div style="background:#0f172a;padding:20px 24px;display:flex;align-items:center;justify-content:space-between;">
      <div style="color:#f8fafc;font-size:17px;font-weight:700;letter-spacing:0.3px;">ClusterPilot</div>
      <span style="display:inline-block;padding:3px 10px;border-radius:999px;background:{badge_color};color:#ffffff;font-size:12px;font-weight:600;">{_h(badge_text)}</span>
    </div>
    <div style="padding:24px;">
      <h2 style="margin:0 0 8px 0;font-size:18px;color:#0f172a;">{_h(title)}</h2>
      <p style="margin:0 0 18px 0;font-size:14px;line-height:1.6;color:#475569;">{_h(subtitle)}</p>
      <table style="width:100%;border-collapse:collapse;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;overflow:hidden;">
        {rows_html}
      </table>
      <p style="margin:18px 0 0 0;font-size:13px;line-height:1.6;color:#64748b;">{_h(footer_note)}</p>
    </div>
    <div style="padding:14px 24px;background:#f8fafc;border-top:1px solid #e2e8f0;font-size:12px;color:#94a3b8;text-align:center;">
      此邮件由 ClusterPilot 算力管理平台自动发送，请勿直接回复。
    </div>
  </div>
</body>
</html>"""


def send_email(to_emails: List[str], subject: str, body: str, html_body: Optional[str] = None) -> Tuple[bool, str]:
    """Send an email (plain text + optional styled HTML) using the admin-configured SMTP settings."""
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
        if html_body:
            msg.add_alternative(html_body, subtype="html")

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
    if not cfg.get("host"):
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
        html_body = _build_email_html(
            badge_text=f"不足 {h_label} 小时",
            badge_color="#d97706" if trigger_h > 6 else "#dc2626",
            title=f"算力节点即将到期：{srv['name']}",
            subtitle=f"检测到以下算力节点距离到期释放已不足 {h_label} 小时，请及时备份训练产物、续期或调整任务调度。",
            rows=[
                ("节点名称", str(srv["name"])),
                ("连接地址", f"{srv['username']}@{srv['host']}:{srv['port']}"),
                ("剩余时间", rem_str),
                ("到期时间", rel_dt),
                ("当前状态", "在线" if srv.get("status") == "online" else str(srv.get("status") or "-")),
            ],
            footer_note="您可以在 ClusterPilot 算力管理页面修改该节点的到期时间或自定义多个倒计时提醒阈值。",
        )
        ok, _ = send_email(recipients, subject, body, html_body=html_body)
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
