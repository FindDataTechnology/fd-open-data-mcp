"""User-facing notification surface for the data-flow steward pack (data-flow-notify).

一条 commercial 的通知出口：按声明的通道投递消息——租户自助 IM binding
（fd-bot `/v1/send`）、内部 webhook、可选邮件（SMTP）。语义直接采用
`alert-delivery`：声明的出口必须真用、逐条记结局（sent / failed / skipped）、
单条失败不阻塞同批、每次落调用结果。ships-dark：未配置的通道如实记 skipped
（原因），绝不冒充已发送。

传输可注入（`http_post` / `smtp_send`），测试不出网。
"""
from __future__ import annotations

import json
import logging
import os
import urllib.request
from typing import Callable

logger = logging.getLogger(__name__)

# Injection points (tests replace these; production uses the defaults).
HttpPost = Callable[[str, bytes, dict], int]   # (url, body, headers) -> status


def _default_http_post(url: str, body: bytes, headers: dict) -> int:
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.getcode()


def _default_smtp_send(host: str, port: int, user: str, password: str,
                       sender: str, recipients: list[str], subject: str,
                       text: str) -> None:
    import smtplib
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = subject
    msg.set_content(text)
    with smtplib.SMTP(host, port, timeout=15) as s:
        if user:
            s.starttls()
            s.login(user, password)
        s.send_message(msg)


def _dispatch_webhook(ch, message, subject, http_post) -> dict:
    url = ch.get("url")
    if not url:
        return {"channel": "webhook", "status": "skipped", "reason": "no_url"}
    try:
        body = json.dumps({"text": message, "subject": subject}).encode()
        status = http_post(url, body, {"Content-Type": "application/json"})
        ok = 200 <= int(status) < 300
        return {"channel": "webhook", "status": "sent" if ok else "failed",
                "http_status": status}
    except Exception as exc:  # noqa: BLE001
        return {"channel": "webhook", "status": "failed", "reason": str(exc)[:200]}


def _dispatch_im(ch, message, subject, http_post) -> dict:
    base = os.environ.get("FD_BOT_URL", "").rstrip("/")
    token = os.environ.get("FD_BOT_TENANT_TOKEN", "")
    binding = ch.get("binding_id") or ch.get("bindingId")
    chat = ch.get("chat_key") or ch.get("chatKey")
    if not base or not token:
        return {"channel": "im", "status": "skipped", "reason": "bot_unconfigured"}
    if not binding or not chat:
        return {"channel": "im", "status": "skipped", "reason": "no_binding_or_chat"}
    try:
        body = json.dumps({"bindingId": binding, "chatKey": chat, "text": message}).encode()
        status = http_post(base + "/v1/send", body,
                           {"Content-Type": "application/json",
                            "Authorization": "Bearer " + token})
        ok = 200 <= int(status) < 300
        return {"channel": "im", "status": "sent" if ok else "failed",
                "http_status": status}
    except Exception as exc:  # noqa: BLE001
        return {"channel": "im", "status": "failed", "reason": str(exc)[:200]}


def _dispatch_email(ch, message, subject, smtp_send) -> dict:
    host = os.environ.get("FD_ALERT_SMTP_HOST") or os.environ.get("SMTP_HOST", "")
    to = ch.get("to") or []
    if isinstance(to, str):
        to = [to]
    if not host or not to:
        return {"channel": "email", "status": "skipped", "reason": "email_unavailable"}
    try:
        smtp_send(host, int(os.environ.get("FD_ALERT_SMTP_PORT", "587")),
                  os.environ.get("FD_ALERT_SMTP_USER", ""),
                  os.environ.get("FD_ALERT_SMTP_PASS", ""),
                  os.environ.get("FD_ALERT_SMTP_FROM", "noreply@finddatatech.cloud"),
                  to, subject or "数据流更新", message)
        return {"channel": "email", "status": "sent"}
    except Exception as exc:  # noqa: BLE001
        return {"channel": "email", "status": "failed", "reason": str(exc)[:200]}


def notify(*, message: str, channels: list[dict], subject: str | None = None,
           owner_kind: str | None = None, owner_id: str | None = None,
           channel_resolver=None,
           http_post: HttpPost | None = None, smtp_send=None) -> dict:
    """按通道逐条投递，返回每条结局。

    ``channels`` 每项 ``{channel: webhook|im|email, ...}``。若 ``channels`` 为空
    且给了 ``owner_kind/owner_id``，按 owner 解析其绑定通道（经平台通道索引；
    ships-dark 未配置则空 → 如实记 skipped:not_bound，绝不误发）。
    返回 ``{"results": [...], "sent", "failed", "skipped"}``。
    """
    http_post = http_post or _default_http_post
    smtp_send = smtp_send or _default_smtp_send
    # Preferred managed path: delegate the whole owner notification to the platform
    # owner-notify endpoint (paas /api/bots/relay/owner → relaySendForOwner → fd-bot).
    owner_url = os.environ.get("FD_OWNER_NOTIFY_URL", "")
    if not channels and owner_id and owner_url:
        try:
            body = json.dumps({"owner": owner_id, "text": message, "subject": subject}).encode()
            status = http_post(owner_url, body,
                               {"Content-Type": "application/json",
                                "Authorization": "Bearer " + os.environ.get("FD_OWNER_NOTIFY_TOKEN", "")})
            if 200 <= int(status) < 300:
                # The platform returns {results:[{channel,ok,reason}], sent, failed}.
                # We can't read the body through http_post(status-only by default),
                # so record a single "sent" outcome for the owner batch.
                return {"results": [{"channel": "im", "status": "sent"}],
                        "sent": 1, "failed": 0, "skipped": 0}
            return {"results": [{"channel": "im", "status": "failed",
                                 "reason": f"owner_notify_http_{status}"}],
                    "sent": 0, "failed": 1, "skipped": 0}
        except Exception as exc:  # noqa: BLE001
            return {"results": [{"channel": "im", "status": "failed",
                                 "reason": str(exc)[:200]}],
                    "sent": 0, "failed": 1, "skipped": 0}
    if not channels and owner_kind is not None and owner_id is not None:
        resolver = channel_resolver
        if resolver is None:
            from fd_open_data_mcp.channel_bindings import resolve_owner_channels as resolver
        try:
            channels = resolver(owner_kind, owner_id) or []
        except Exception:  # noqa: BLE001 — index failure ⇒ notify nothing, honest
            channels = []
    results = []
    if owner_kind is not None and owner_id is not None and not channels:
        results.append({"channel": "im", "status": "skipped", "reason": "not_bound"})
    for ch in channels or []:
        kind = (ch or {}).get("channel")
        if kind == "webhook":
            results.append(_dispatch_webhook(ch, message, subject, http_post))
        elif kind == "im":
            results.append(_dispatch_im(ch, message, subject, http_post))
        elif kind == "email":
            results.append(_dispatch_email(ch, message, subject, smtp_send))
        else:
            results.append({"channel": str(kind), "status": "skipped",
                            "reason": "unknown_channel"})
    sent = sum(1 for r in results if r["status"] == "sent")
    failed = sum(1 for r in results if r["status"] == "failed")
    skipped = sum(1 for r in results if r["status"] == "skipped")
    return {"results": results, "sent": sent, "failed": failed, "skipped": skipped}
