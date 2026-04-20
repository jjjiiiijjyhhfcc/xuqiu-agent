"""
Email sending engine — SMTP connection, rate limiting, batch processing.
Supports: first_touch / follow_up_1 / follow_up_2 send types.
"""
from __future__ import annotations

import logging
import smtplib
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import Optional

from agent_app.config import Settings
from agent_app.storage import Storage

logger = logging.getLogger(__name__)

SEND_TYPES = ("first_touch", "follow_up_1", "follow_up_2")
SEND_TYPE_LABELS = {
    "first_touch": "首封邮件",
    "follow_up_1": "第一次跟进",
    "follow_up_2": "第二次跟进",
}


def _build_html_body(text_body: str, unsubscribe_url: str = "", company: str = "") -> str:
    escaped = text_body.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    html_body = escaped.replace("\n", "<br>\n")
    footer = ""
    if unsubscribe_url:
        footer = (
            f'<br><hr style="border:none;border-top:1px solid #eee;margin:24px 0 12px">'
            f'<p style="font-size:11px;color:#999;">如果您不希望继续收到此类邮件，'
            f'<a href="{unsubscribe_url}?company={company}" style="color:#999;">点击退订</a></p>'
        )
    return f"""<!DOCTYPE html>
<html><head><meta charset="utf-8"></head>
<body style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;
font-size:14px;line-height:1.7;color:#333;max-width:600px;margin:0 auto;padding:20px;">
{html_body}
{footer}
</body></html>"""


def _create_smtp_connection(settings: Settings) -> smtplib.SMTP:
    return _create_smtp_from_params(
        host=settings.smtp_host, port=settings.smtp_port,
        user=settings.smtp_user, password=settings.smtp_password,
        use_ssl=False, use_tls=settings.smtp_use_tls,
    )


def _create_smtp_from_params(host: str, port: int, user: str, password: str,
                              use_ssl: bool = False, use_tls: bool = True) -> smtplib.SMTP:
    if use_ssl:
        server = smtplib.SMTP_SSL(host, port, timeout=30)
    else:
        server = smtplib.SMTP(host, port, timeout=30)
        server.ehlo()
        if use_tls:
            server.starttls()
            server.ehlo()
    if user and password:
        server.login(user, password)
    return server


def create_smtp_from_account(account_row) -> smtplib.SMTP:
    return _create_smtp_from_params(
        host=account_row["smtp_host"], port=int(account_row["smtp_port"]),
        user=account_row["smtp_user"], password=account_row["smtp_password"],
        use_ssl=bool(account_row["use_ssl"]), use_tls=bool(account_row["use_tls"]),
    )


def test_smtp_account(account_row) -> tuple[bool, str]:
    try:
        conn = create_smtp_from_account(account_row)
        conn.noop()
        conn.quit()
        return True, "连接成功"
    except smtplib.SMTPAuthenticationError as exc:
        return False, f"认证失败：用户名或密码/授权码错误 ({exc.smtp_code})"
    except smtplib.SMTPConnectError as exc:
        return False, f"连接失败：无法连接到 {account_row['smtp_host']}:{account_row['smtp_port']}"
    except Exception as exc:
        return False, f"测试失败：{exc}"


def send_single_email(
    settings: Settings,
    to_email: str,
    to_name: str,
    subject: str,
    body: str,
    company: str = "",
    smtp_conn: Optional[smtplib.SMTP] = None,
    from_addr_override: str = "",
    from_name_override: str = "",
) -> None:
    from_addr = from_addr_override or settings.smtp_from_email
    from_name = from_name_override or settings.smtp_from_name

    msg = MIMEMultipart("alternative")
    msg["From"] = f"{from_name} <{from_addr}>"
    msg["To"] = f"{to_name} <{to_email}>" if to_name else to_email
    msg["Subject"] = subject
    msg["Reply-To"] = from_addr

    msg.attach(MIMEText(body, "plain", "utf-8"))
    html = _build_html_body(body, settings.email_unsubscribe_url, company)
    msg.attach(MIMEText(html, "html", "utf-8"))

    conn = smtp_conn
    close_after = False
    if conn is None:
        conn = _create_smtp_connection(settings)
        close_after = True

    try:
        conn.sendmail(from_addr, [to_email], msg.as_string())
    finally:
        if close_after:
            try:
                conn.quit()
            except Exception:
                pass


def _get_draft_body(draft_row, send_type: str) -> str:
    if send_type == "follow_up_1":
        return str(draft_row["follow_up_1"] or "")
    if send_type == "follow_up_2":
        return str(draft_row["follow_up_2"] or "")
    return str(draft_row["first_touch"] or "")


def run_batch_send(
    storage: Storage,
    settings: Settings,
    campaign_id: int,
    send_type: str = "first_touch",
    created_by: Optional[int] = None,
    on_progress=None,
    email_account_id: Optional[int] = None,
) -> int:
    account_row = None
    if email_account_id:
        account_row = storage.get_email_account(email_account_id)
        if not account_row:
            raise RuntimeError("所选发送账户不存在")
        if not account_row["is_verified"]:
            raise RuntimeError("所选发送账户未验证，请先测试连接")
    elif not settings.smtp_configured:
        raise RuntimeError("请先添加并验证一个发送邮箱账户，或在 .env 中配置全局 SMTP")

    if send_type not in SEND_TYPES:
        raise ValueError(f"send_type 必须是: {', '.join(SEND_TYPES)}")

    drafts = storage.list_drafts(campaign_id)
    approved_drafts = [d for d in drafts if str(d["status"]) == "approved"]
    if not approved_drafts:
        raise RuntimeError("没有已审批的草稿，请先审批草稿再发送")

    sendable = []
    for draft in approved_drafts:
        lead_id = int(draft["lead_id"])
        if storage.is_lead_suppressed(lead_id):
            continue
        lead = storage.get_lead(lead_id)
        if not lead:
            continue
        email = str(lead["email"] or "").strip()
        if not email or "@" not in email:
            continue
        body = _get_draft_body(draft, send_type)
        if not body.strip():
            continue
        sendable.append({
            "draft_id": int(draft["id"]),
            "lead_id": lead_id,
            "to_email": email,
            "to_name": str(lead["contact_name"] or ""),
            "subject": str(draft["subject"]),
            "body": body,
            "company": str(draft["company"]),
        })

    if not sendable:
        raise RuntimeError("没有可发送的邮件（需要已审批草稿 + 线索有邮箱 + 未被抑制）")

    batch_id = storage.create_send_batch(campaign_id, send_type, len(sendable), created_by)

    for item in sendable:
        storage.insert_send_log(
            batch_id=batch_id,
            draft_id=item["draft_id"],
            lead_id=item["lead_id"],
            to_email=item["to_email"],
            to_name=item["to_name"],
            subject=item["subject"],
            body=item["body"],
            send_type=send_type,
        )

    storage.conn.execute("UPDATE email_send_batches SET status = 'sending' WHERE id = ?", (batch_id,))
    storage.conn.commit()

    smtp_conn = None
    from_addr = ""
    from_name = ""
    try:
        if account_row:
            smtp_conn = create_smtp_from_account(account_row)
            from_addr = account_row["email_address"]
            from_name = account_row["from_name"] or ""
            storage.touch_email_account(email_account_id)
        else:
            smtp_conn = _create_smtp_connection(settings)
    except Exception as exc:
        logger.error("SMTP connection failed: %s", exc)
        for log in storage.list_pending_send_logs(batch_id):
            storage.mark_send_log_failed(int(log["id"]), f"SMTP连接失败: {exc}")
        storage.update_send_batch_progress(batch_id)
        raise RuntimeError(f"SMTP 连接失败: {exc}") from exc

    interval = 1.0 / max(settings.email_rate_limit, 0.1)
    sent_count = 0

    try:
        pending = storage.list_pending_send_logs(batch_id)
        for i, log in enumerate(pending):
            log_id = int(log["id"])
            try:
                send_single_email(
                    settings,
                    to_email=log["to_email"],
                    to_name=log["to_name"],
                    subject=log["subject"],
                    body=log["body"],
                    company="",
                    smtp_conn=smtp_conn,
                    from_addr_override=from_addr,
                    from_name_override=from_name,
                )
                storage.mark_send_log_sent(log_id)
                sent_count += 1
            except smtplib.SMTPRecipientsRefused as exc:
                storage.mark_send_log_failed(log_id, f"收件人被拒绝: {exc}")
            except smtplib.SMTPException as exc:
                storage.mark_send_log_failed(log_id, f"SMTP错误: {exc}")
                try:
                    smtp_conn.quit()
                except Exception:
                    pass
                try:
                    smtp_conn = _create_smtp_connection(settings)
                except Exception as reconn_exc:
                    for remaining in storage.list_pending_send_logs(batch_id):
                        storage.mark_send_log_failed(int(remaining["id"]), f"SMTP重连失败: {reconn_exc}")
                    break
            except Exception as exc:
                storage.mark_send_log_failed(log_id, str(exc)[:500])

            if on_progress:
                progress = storage.update_send_batch_progress(batch_id)
                on_progress(i + 1, len(pending), progress)

            if i < len(pending) - 1:
                time.sleep(interval)
    finally:
        if smtp_conn:
            try:
                smtp_conn.quit()
            except Exception:
                pass
        storage.update_send_batch_progress(batch_id)

    return batch_id
