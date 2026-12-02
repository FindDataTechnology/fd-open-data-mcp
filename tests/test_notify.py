"""Notify surface: per-channel outcomes, single failure isolation (data-flow-notify)."""
from __future__ import annotations

from fd_open_data_mcp.notify import notify


def test_webhook_sent():
    calls = {}
    def hp(url, body, headers):
        calls["url"] = url
        return 200
    out = notify(message="hi", channels=[{"channel": "webhook", "url": "https://hook/x"}],
                 http_post=hp)
    assert out["sent"] == 1 and out["results"][0]["status"] == "sent"
    assert calls["url"] == "https://hook/x"


def test_im_unconfigured_skips(monkeypatch):
    monkeypatch.delenv("FD_BOT_URL", raising=False)
    monkeypatch.delenv("FD_BOT_TENANT_TOKEN", raising=False)
    out = notify(message="hi", channels=[{"channel": "im", "binding_id": "b", "chat_key": "c"}],
                 http_post=lambda *a: 200)
    assert out["skipped"] == 1 and out["results"][0]["reason"] == "bot_unconfigured"


def test_im_configured_sends(monkeypatch):
    monkeypatch.setenv("FD_BOT_URL", "https://bot")
    monkeypatch.setenv("FD_BOT_TENANT_TOKEN", "tk")
    seen = {}
    def hp(url, body, headers):
        seen["url"] = url; seen["auth"] = headers.get("Authorization")
        return 200
    out = notify(message="hi", channels=[{"channel": "im", "binding_id": "b", "chat_key": "c"}],
                 http_post=hp)
    assert out["sent"] == 1 and seen["url"] == "https://bot/v1/send"
    assert seen["auth"] == "Bearer tk"


def test_email_unavailable_skips(monkeypatch):
    monkeypatch.delenv("FD_ALERT_SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    out = notify(message="hi", channels=[{"channel": "email", "to": ["a@b.c"]}],
                 smtp_send=lambda *a: None)
    assert out["skipped"] == 1 and out["results"][0]["reason"] == "email_unavailable"


def test_one_failure_does_not_block_others():
    def hp(url, body, headers):
        if "bad" in url:
            raise RuntimeError("boom")
        return 200
    out = notify(message="hi", channels=[
        {"channel": "webhook", "url": "https://bad"},
        {"channel": "webhook", "url": "https://good"}], http_post=hp)
    assert out["sent"] == 1 and out["failed"] == 1
    statuses = [r["status"] for r in out["results"]]
    assert statuses == ["failed", "sent"]


def test_unknown_channel_skipped():
    out = notify(message="hi", channels=[{"channel": "carrier-pigeon"}])
    assert out["skipped"] == 1 and out["results"][0]["reason"] == "unknown_channel"
