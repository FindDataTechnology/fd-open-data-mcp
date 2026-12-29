"""W3.5：facet work tool executor 的落点——``crawl_run_task`` 工具 + ``POST /local/rpc`` 桥。

两条契约，都离线可验（不抓真网）：
1. ``crawl_run_task``：owner 作用域执行一条自己的 CrawlTask，写 runs.jsonl 账本，成功
   ``status=delivered``；别人的任务 ``not_found``，不在允许集的 owner ``forbidden``。
2. ``/local/rpc``：单次 POST JSON-RPC ``tools/call`` → 进程内 ``mcp.call_tool``，**同一
   道鉴权门**（GrantAuthMiddleware + AuthzMiddleware）；非 tools/call 回 -32601，未知工具
   回 -32000 permission_denied；配了 MCP_BEARER_TOKEN 时没带 Bearer 就 401。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from _tool_support import server_face
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.intake import submit_crawl_task
from fd_open_data_mcp.models import CrawlTask


@pytest.fixture(autouse=True, scope="module")
def _local_face_module():
    with server_face("local"):
        yield


def _allow_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("FD_INTAKE_OWNER_IDS", "internal:team-a,internal:team-b")
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    monkeypatch.setenv("FD_LOCAL_NODE_ROOT", str(tmp_path / "node"))
    # 其它测试文件曾直接写 os.environ 留下 token，会让 /local/rpc 401；这里显式清干净
    monkeypatch.delenv("MCP_BEARER_TOKEN", raising=False)


def _fake_run_crawl(calls=None):
    def _run(session, task_id, *, client=None, proxy_client=None):
        if calls is not None:
            calls.append(task_id)
        task = session.get(CrawlTask, task_id)
        if task is not None:
            task.status = "delivered"
            task.outcome = "ok"
            session.flush()
        return {"status": "delivered", "delivery": {"rows": 2, "target": "crawl_result_rows"}}

    return _run


def _submit(session, owner_id="team-a", label="t"):
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id=owner_id,
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=[{"name": "price", "selector": "#p"}], label=label)
    session.commit()
    return snap["id"]


def _unwrap(result):
    sc = getattr(result, "structured_content", None)
    if sc is not None:
        return sc
    return getattr(result, "data", result)


def _rpc(app, payload, *, headers=None, client=("127.0.0.1", 5000)):
    import httpx

    async def go():
        transport = httpx.ASGITransport(app=app, client=client)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            return await c.post("/local/rpc", json=payload, headers=headers or {})

    return asyncio.run(go())


def _app():
    from starlette.middleware import Middleware

    from fd_open_data_mcp.server import GrantAuthMiddleware, mcp

    return mcp.http_app(middleware=[Middleware(GrantAuthMiddleware)])


# ── crawl_run_task 工具 ─────────────────────────────────────────────────────
def test_crawl_run_task_runs_own_task_writes_ledger_and_returns_delivered(session, tmp_path, monkeypatch):
    import fd_open_data_mcp.intake as intake_mod

    _allow_owner(monkeypatch, tmp_path)
    monkeypatch.setattr(intake_mod, "run_crawl_task", _fake_run_crawl())
    task_id = _submit(session)

    from fd_open_data_mcp.server import mcp

    out = _unwrap(asyncio.run(mcp.call_tool(
        "crawl_run_task", {"owner_kind": "internal", "owner_id": "team-a", "task_id": task_id})))
    assert out["status"] == "delivered", out
    assert out["task_id"] == task_id
    assert out["owner_id"] == "team-a"
    assert out["rows"] == 2
    assert out["next_run_utc"] is None  # 一次性任务没有排期
    assert "delivered" in json.dumps(out, ensure_ascii=False)

    ledger = tmp_path / "node" / "runs.jsonl"
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["status"] == "delivered"

    # 别人的任务 → not_found（不区分「不存在」与「无权看」）
    other = _unwrap(asyncio.run(mcp.call_tool(
        "crawl_run_task", {"owner_kind": "internal", "owner_id": "team-b", "task_id": task_id})))
    assert other["status"] == "not_found"

    # 不在部署允许集的 owner → forbidden（零执行）
    denied = _unwrap(asyncio.run(mcp.call_tool(
        "crawl_run_task", {"owner_kind": "internal", "owner_id": "nobody", "task_id": task_id})))
    assert denied["error"] == "forbidden"
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1


def test_local_ledger_rows_reads_delivery_rows_written(session, tmp_path, monkeypatch):
    """真实 intake.run_crawl_task 的 delivery 用 rows_written —— 账本 rows 不能落成 null。"""
    from fd_open_data_mcp.localnode import runner
    from fd_open_data_mcp.models import CrawlTask

    _allow_owner(monkeypatch, tmp_path)
    monkeypatch.setenv("FD_MCP_B_TIER_ENABLED", "all")
    task_id = _submit(session)
    task = session.get(CrawlTask, task_id)
    rec = runner.run_task_local(
        session, task, root=tmp_path / "node",
        run_crawl=lambda s, tid, **kw: {
            "status": "delivered",
            "delivery": {"destination": "team:team-a", "path": str(tmp_path / "t.jsonl"), "rows_written": 3},
        })
    assert rec["status"] == "delivered" and rec["rows"] == 3

# ── POST /local/rpc 桥 ──────────────────────────────────────────────────────
def test_local_rpc_bridge_calls_the_tool_through_the_same_auth_gate(session, tmp_path, monkeypatch):
    import fd_open_data_mcp.intake as intake_mod

    _allow_owner(monkeypatch, tmp_path)
    calls: list[int] = []
    monkeypatch.setattr(intake_mod, "run_crawl_task", _fake_run_crawl(calls))
    task_id = _submit(session)
    app = _app()

    resp = _rpc(app, {
        "jsonrpc": "2.0", "id": "work-abc", "method": "tools/call",
        "params": {"name": "crawl_run_task",
                   "arguments": {"owner_kind": "internal", "owner_id": "team-a", "task_id": task_id}},
    })
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["jsonrpc"] == "2.0" and body["id"] == "work-abc"
    result = body["result"]
    assert result["isError"] is False
    text = result["content"][0]["text"]
    assert "delivered" in text
    assert json.loads(text)["task_id"] == task_id
    assert calls == [task_id]

    # 非 tools/call → -32601；未知工具 → -32000 permission_denied（同一张 scope 表裁决）
    wrong_method = _rpc(app, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).json()
    assert wrong_method["error"]["code"] == -32601
    unknown = _rpc(app, {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": "no_such_tool", "arguments": {}}}).json()
    assert unknown["error"]["code"] == -32000
    assert "permission_denied" in unknown["error"]["message"]

    bad = _rpc(app, {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"arguments": {}}}).json()
    assert bad["error"]["code"] == -32602


def test_local_rpc_bridge_respects_legacy_bearer_and_loopback_only_gate(session, tmp_path, monkeypatch):
    _allow_owner(monkeypatch, tmp_path)
    monkeypatch.setenv("MCP_BEARER_TOKEN", "secret-token")
    app = _app()

    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "crawl_run_task",
                          "arguments": {"owner_kind": "internal", "owner_id": "team-a", "task_id": 9999}}}

    # 配了 token：没带 Bearer → 401（/local/rpc 不在免鉴权表里）；非回环没带也 401
    no_auth = _rpc(app, payload, client=("127.0.0.1", 5000))
    assert no_auth.status_code == 401
    # 带上 legacy bearer → 过门，工具正常执行（任务不存在 → not_found，isError=false）
    ok = _rpc(app, payload, headers={"authorization": "Bearer secret-token"})
    assert ok.status_code == 200, ok.text
    result = ok.json()["result"]
    assert result["isError"] is False and "not_found" in result["content"][0]["text"]
    # 错的 token → 401
    wrong = _rpc(app, payload, headers={"authorization": "Bearer nope"})
    assert wrong.status_code == 401