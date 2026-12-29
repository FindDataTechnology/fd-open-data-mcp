"""Built-in cloud crawl request: login-grant owner binding + target_url probe flow."""
from __future__ import annotations

import asyncio
import json

import pytest

from fd_open_data_mcp.authz import Grant


def _call_tool(name: str, arguments: dict):
    from fd_open_data_mcp.server import mcp

    return asyncio.run(mcp.call_tool(name, arguments))


def _payload(result):
    if result.structured_content is not None:
        data = result.structured_content
        if isinstance(data, dict) and set(data) == {"result"}:
            return data["result"]
        return data
    return json.loads(result.content[0].text)


@pytest.fixture()
def grant(monkeypatch):
    g = Grant(sub="user-42", scopes=frozenset({"data:read", "data:crawl:request"}))
    monkeypatch.setattr("fd_open_data_mcp.authz.current_request_grant", lambda: g)
    for var in ("FD_INTAKE_OWNER_KIND", "FD_INTAKE_OWNER_ID", "FD_INTAKE_OWNER_IDS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("FD_INTAKE_GRANT_OWNER_KIND", raising=False)
    return g


def _fake_probe(ok=True, spec=None, **overrides):
    out = {
        "ok": ok,
        "final_url": "https://example.com/list",
        "title": "示例列表",
        "tables": [],
        "field_candidates": [],
        "suggested_extraction_spec": spec,
        "stage": None,
        "reason": None,
    }
    out.update(overrides)
    return out


def test_login_grant_binds_owner_without_deployment_allowlist(session, grant, monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=[{"name": "title", "selector": "h1"}]),
    )

    out = _payload(_call_tool(
        "crawl_request",
        {"target_url": "https://example.com/list", "cadence": "daily"},
    ))
    assert out.get("error") is None, out
    task = out["task"]
    assert task["owner_kind"] == "wire" and task["owner_id"] == "user-42"
    assert out["schedule"]["valid"] is True
    assert out["schedule"]["tz"] == "UTC" and "UTC" in out["schedule"]["human"]
    assert out["schedule"]["next_run_local"]

    status = _payload(_call_tool("crawl_request_status", {}))
    assert status["count"] == 1
    assert status["tasks"][0]["owner_id"] == "user-42"

    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": False}))
    assert detail["task"]["id"] == task["id"]


def test_login_grant_rejects_foreign_explicit_owner(session, grant):
    out = _payload(_call_tool(
        "crawl_request",
        {"owner_kind": "wire", "owner_id": "someone-else",
         "target_url": "https://example.com/list"},
    ))
    assert out["error"] == "forbidden"
    status = _payload(_call_tool(
        "crawl_request_status", {"owner_kind": "wire", "owner_id": "someone-else"}))
    assert status["error"] == "forbidden"


def test_dry_run_returns_probe_evidence_without_creating_task(session, grant, monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=[{"name": "title", "selector": "h1"}]),
    )

    out = _payload(_call_tool(
        "crawl_request",
        {"target_url": "https://example.com/list", "dry_run": True,
         "cadence": "daily"},
    ))
    assert out["status"] == "probe_only"
    assert out["probe"]["title"] == "示例列表"
    assert out["schedule"]["valid"] is True

    status = _payload(_call_tool("crawl_request_status", {}))
    assert status["count"] == 0


def test_structured_page_auto_creates_or_asks_for_fields(session, grant, monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=None),
    )
    out = _payload(_call_tool(
        "crawl_request", {"target_url": "https://example.com/list"}))
    assert out["status"] == "needs_fields"
    assert out["probe"]["title"] == "示例列表"

    status = _payload(_call_tool("crawl_request_status", {}))
    assert status["count"] == 0


def test_without_grant_fails_closed_at_the_gate(session, monkeypatch):
    from fastmcp.exceptions import ToolError

    monkeypatch.setattr("fd_open_data_mcp.authz.current_request_grant", lambda: None)
    for var in ("FD_INTAKE_OWNER_KIND", "FD_INTAKE_OWNER_ID", "FD_INTAKE_OWNER_IDS"):
        monkeypatch.delenv(var, raising=False)

    with pytest.raises(ToolError, match="permission_denied"):
        _call_tool("crawl_request", {"target_url": "https://example.com/list"})