"""Channel resolution + owner-bound notify (notification-channel-binding)."""
from __future__ import annotations

import json

from fd_open_data_mcp.channel_bindings import resolve_owner_channels
from fd_open_data_mcp.notify import notify


def test_resolve_unconfigured_is_empty(monkeypatch):
    monkeypatch.delenv("FD_CHANNEL_INDEX_URL", raising=False)
    assert resolve_owner_channels("wire", "c42") == []


def test_resolve_maps_and_filters(monkeypatch):
    monkeypatch.setenv("FD_CHANNEL_INDEX_URL", "https://idx/channels")
    monkeypatch.setenv("FD_CHANNEL_INDEX_TOKEN", "tk")
    seen = {}
    def fake(url, headers):
        seen["url"] = url
        return {"channels": [
            {"name": "我的企微", "binding_id": "b1", "chat_key": "k1"},
            {"name": "bad", "binding_id": "", "chat_key": "k2"},  # filtered
        ]}
    out = resolve_owner_channels("wire", "c42", http_get=fake)
    assert out == [{"channel": "im", "binding_id": "b1", "chat_key": "k1",
                    "name": "我的企微"}]
    assert "owner_id=c42" in seen["url"]


def test_notify_resolves_owner_channel_and_sends(monkeypatch):
    monkeypatch.setenv("FD_BOT_URL", "https://bot")
    monkeypatch.setenv("FD_BOT_TENANT_TOKEN", "tk")
    out = notify(message="hi", channels=[],
                 owner_kind="wire", owner_id="c42",
                 channel_resolver=lambda k, i: [
                     {"channel": "im", "binding_id": "b", "chat_key": "c"}],
                 http_post=lambda *a: 200)
    assert out["sent"] == 1


def test_notify_owner_unbound_is_skipped_not_bound(monkeypatch):
    monkeypatch.delenv("FD_BOT_URL", raising=False)
    out = notify(message="hi", channels=[], owner_kind="wire", owner_id="c42",
                 channel_resolver=lambda k, i: [])
    assert out["skipped"] == 1 and out["results"][0]["reason"] == "not_bound"


def test_notify_owner_endpoint_delegates(monkeypatch):
    monkeypatch.setenv("FD_OWNER_NOTIFY_URL", "https://paas/api/bots/relay/owner")
    seen = {}
    def hp(url, body, headers):
        seen["url"] = url
        return 200
    out = notify(message="hi", channels=[], owner_kind="wire", owner_id="c42",
                 http_post=hp)
    assert out["sent"] == 1 and seen["url"].endswith("/api/bots/relay/owner")


def test_notify_owner_endpoint_reads_per_channel_results(monkeypatch):
    monkeypatch.setenv("FD_OWNER_NOTIFY_URL", "https://paas/api/bots/relay/owner")
    body = json.dumps({"results": [
        {"channel": "wecom", "ok": False, "reason": "wecom_81013_user_invalid"},
        {"channel": "slack", "ok": True},
    ], "sent": 1, "failed": 1})
    out = notify(message="hi", channels=[], owner_kind="wire", owner_id="c42",
                 http_post=lambda *a: (200, body))
    # A genuine per-channel failure must never be reported as sent.
    assert out["sent"] == 1 and out["failed"] == 1
    assert [r["status"] for r in out["results"]] == ["failed", "sent"]
    assert out["results"][0]["reason"] == "wecom_81013_user_invalid"


def test_notify_owner_endpoint_empty_results_is_not_bound(monkeypatch):
    monkeypatch.setenv("FD_OWNER_NOTIFY_URL", "https://paas/api/bots/relay/owner")
    out = notify(message="hi", channels=[], owner_kind="wire", owner_id="c42",
                 http_post=lambda *a: (200, json.dumps(
                     {"results": [], "sent": 0, "failed": 0})))
    assert out["skipped"] == 1 and out["results"][0]["reason"] == "not_bound"


def test_notify_owner_endpoint_failure(monkeypatch):
    monkeypatch.setenv("FD_OWNER_NOTIFY_URL", "https://paas/api/bots/relay/owner")
    out = notify(message="hi", channels=[], owner_kind="wire", owner_id="c42",
                 http_post=lambda *a: 503)
    assert out["failed"] == 1
