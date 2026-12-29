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


def test_cloud_runner_executes_request_and_status_returns_result(
        session, grant, monkeypatch, tmp_path):
    import httpx

    from fd_open_data_mcp.localnode import runner as R

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(
            final_url="http://8.8.8.8/list",
            spec=[{"name": "title", "selector": "title"}],
        ),
    )
    out = _payload(_call_tool(
        "crawl_request",
        {"target_url": "http://8.8.8.8/list"},
    ))
    assert out.get("error") is None, out
    task = out["task"]
    assert task["status"] == "submitted"
    assert task["owner_kind"] == "wire" and task["owner_id"] == "user-42"

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, text="<html><head><title>Example Domain</title></head><body>ok</body></html>")),
        follow_redirects=False)
    run = R.run_due(session, root=tmp_path / "node", client=client)
    assert run["due_count"] == 1
    assert run["executed"][0]["status"] == "delivered"

    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": True}))
    assert detail["task"]["status"] == "delivered"
    assert detail["result"]["total"] == 1
    assert detail["result"]["rows"][0]["title"] == "Example Domain"


def test_cloud_runner_watch_loop_runs_more_than_one_cycle(
        session, grant, monkeypatch, tmp_path):
    import httpx

    from fd_open_data_mcp import db as dbmod
    from fd_open_data_mcp.localnode import runner as R

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(
            final_url="http://8.8.8.8/list",
            spec=[{"name": "title", "selector": "title"}],
        ),
    )
    out = _payload(_call_tool(
        "crawl_request", {"target_url": "http://8.8.8.8/list"}))
    task = out["task"]
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="<title>Watched</title>")),
        follow_redirects=False)
    cycles = []
    sleeps = []
    stats = R.run_forever(
        lambda: dbmod.get_database().get_session(),
        max_cycles=2, interval_seconds=3, sleep=sleeps.append,
        on_cycle=cycles.append,
        root=tmp_path / "node", client=client)
    assert stats == {"cycles": 2, "executed": 1, "last_error": None}
    assert [c["due_count"] for c in cycles] == [1, 0]
    assert [len(c["executed"]) for c in cycles] == [1, 0]
    assert sleeps == [3]
    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": True}))
    assert detail["task"]["status"] == "delivered"
    assert detail["result"]["rows"][0]["title"] == "Watched"


def test_b_tier_disabled_returns_structured_error(session, grant, monkeypatch):
    monkeypatch.setenv("FD_MCP_B_TIER_ENABLED", "off")
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=[{"name": "title", "selector": "h1"}]),
    )
    out = _payload(_call_tool(
        "crawl_request", {"target_url": "https://example.com/list"}))
    assert out["error"] == "crawl_request_rejected"
    assert "b-tier:disabled" in out["detail"]