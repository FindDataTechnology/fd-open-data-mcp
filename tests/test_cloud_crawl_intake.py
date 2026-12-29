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

# ── 多行列表/表格云采集 + 失败终态 ──────────────────────────────────────────
TABLE_HTML = """<html><head><title>斗南花市日报</title></head><body>
<table class="quotes">
  <tr><th>品种</th><th>均价</th></tr>
  <tr><td>玫瑰</td><td>12.5</td></tr>
  <tr><td>百合</td><td>18.0</td></tr>
</table></body></html>"""

LIST_PROBE = _fake_probe(
    final_url="http://8.8.8.8/list",
    spec=[{"name": "title", "selector": "title"}],
    suggested_collection={
        "mode": "table",
        "item_selector": "table.quotes tr",
        "fields": [{"name": "品种", "col": 0}, {"name": "均价", "col": 1}],
        "preview_rows": [{"品种": "玫瑰", "均价": "12.5"},
                         {"品种": "百合", "均价": "18.0"}],
        "row_count": 2,
    },
    suggested_item_selector="table.quotes tr",
    suggested_fields=[{"name": "品种", "col": 0}, {"name": "均价", "col": 1}],
    preview_rows=[{"品种": "玫瑰", "均价": "12.5"},
                  {"品种": "百合", "均价": "18.0"}],
    needs_fields=False,
)


def test_crawl_request_auto_list_table_then_runner_returns_rows(
        session, grant, monkeypatch, tmp_path):
    import httpx

    from fd_open_data_mcp.localnode import runner as R

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr("fd_open_data_mcp.source_probe.probe_source",
                        lambda *a, **k: dict(LIST_PROBE))
    out = _payload(_call_tool("crawl_request", {"target_url": "http://8.8.8.8/list"}))
    assert out.get("error") is None, out
    assert out["mode"] == "list"
    task = out["task"]
    assert task["target_spec"] == {"url_template": "http://8.8.8.8/list",
                                   "item_selector": "table.quotes tr"}
    assert task["extraction_spec"] == [{"name": "品种", "col": 0},
                                       {"name": "均价", "col": 1}]
    assert out["probe"]["preview_rows"][0]["品种"] == "玫瑰"

    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=TABLE_HTML)),
        follow_redirects=False)
    run = R.run_due(session, root=tmp_path / "node", client=client)
    assert run["executed"][0]["status"] == "delivered"

    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": True}))
    assert detail["task"]["status"] == "delivered"
    assert detail["result"]["total"] == 2
    assert [r["品种"] for r in detail["result"]["rows"]] == ["玫瑰", "百合"]


def test_crawl_request_dry_run_returns_list_preview(session, grant, monkeypatch):
    monkeypatch.setattr("fd_open_data_mcp.source_probe.probe_source",
                        lambda *a, **k: dict(LIST_PROBE))
    out = _payload(_call_tool(
        "crawl_request", {"target_url": "http://8.8.8.8/list", "dry_run": True}))
    assert out["status"] == "probe_only"
    assert out["probe"]["suggested_collection"]["mode"] == "table"
    assert out["probe"]["preview_rows"][1]["品种"] == "百合"


def test_crawl_request_explicit_item_selector_and_max_rows(
        session, grant, monkeypatch, tmp_path):
    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=[{"name": "title", "selector": "title"}]),
    )
    out = _payload(_call_tool("crawl_request", {
        "target_url": "http://8.8.8.8/list",
        "item_selector": "table.quotes tr",
        "fields": [{"name": "品种", "col": 0}, {"name": "均价", "col": 1}],
        "max_rows": 500,
    }))
    assert out.get("error") is None, out
    assert out["mode"] == "list"
    assert out["task"]["target_spec"]["item_selector"] == "table.quotes tr"
    assert out["task"]["target_spec"]["max_rows"] == 500


def test_runner_marks_failed_on_fetch_exception(session, grant, monkeypatch, tmp_path):
    import httpx

    from fd_open_data_mcp.localnode import runner as R

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(final_url="http://8.8.8.8/list",
                                    spec=[{"name": "title", "selector": "title"}]),
    )
    out = _payload(_call_tool("crawl_request", {"target_url": "http://8.8.8.8/list"}))
    task = out["task"]

    def handler(req):
        raise httpx.ConnectError("boom", request=req)

    client = httpx.Client(transport=httpx.MockTransport(handler),
                          follow_redirects=False)
    run = R.run_due(session, root=tmp_path / "node", client=client)
    assert run["executed"][0]["status"] == "failed"
    assert "boom" in run["executed"][0]["reason"]

    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": False}))
    assert detail["task"]["status"] == "failed"
    assert detail["task"]["outcome"] == "fetch_failed"
    assert "boom" in detail["task"]["reason"]
    # 一次性任务失败后不再到期，不会每个周期无限重试
    assert R.run_due(session, root=tmp_path / "node", client=client)["due_count"] == 0


def test_run_task_local_marks_failed_when_executor_raises(
        session, grant, monkeypatch, tmp_path):
    from fd_open_data_mcp.localnode import runner as R
    from fd_open_data_mcp.models import CrawlTask

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(final_url="http://8.8.8.8/list",
                                    spec=[{"name": "title", "selector": "title"}]),
    )
    out = _payload(_call_tool("crawl_request", {"target_url": "http://8.8.8.8/list"}))
    tid = out["task"]["id"]
    row = session.get(CrawlTask, tid)

    def boom(*a, **k):
        raise RuntimeError("executor exploded")

    rec = R.run_task_local(session, row, root=tmp_path / "node", run_crawl=boom)
    assert rec["status"] == "failed"
    session.expire_all()
    row = session.get(CrawlTask, tid)
    assert row.status == "failed"
    assert row.outcome == "runner_error"
    assert "executor exploded" in row.reason


def test_crawl_request_auto_pagination_then_runner_merges_pages(
        session, grant, monkeypatch, tmp_path):
    import httpx

    from fd_open_data_mcp.localnode import runner as R

    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path))
    paged_probe = dict(
        LIST_PROBE,
        suggested_pagination={
            "next_selector": "a[rel=next]", "sample_next_href": "/list?page=2",
            "text": "下一页",
        },
    )
    monkeypatch.setattr("fd_open_data_mcp.source_probe.probe_source",
                        lambda *a, **k: paged_probe)
    out = _payload(_call_tool("crawl_request", {"target_url": "http://8.8.8.8/list"}))
    assert out.get("error") is None, out
    task = out["task"]
    assert task["target_spec"]["next_selector"] == "a[rel=next]"
    assert task["target_spec"]["max_pages"] == 5
    assert out["pagination"] == {"next_selector": "a[rel=next]", "max_pages": 5}

    def page(rows, next_href=None):
        trs = "".join(f"<tr><td>{n}</td><td>{p}</td></tr>" for n, p in rows)
        link = f'<a rel="next" href="{next_href}">下一页</a>' if next_href else ""
        return ("<html><body><table class='quotes'><tr><th>品种</th><th>均价</th></tr>"
                f"{trs}</table>{link}</body></html>")

    def router(req):
        u = str(req.url)
        if u.endswith("/list"):
            return httpx.Response(200, text=page([("玫瑰", "12.5")], "/list?page=2"))
        if u.endswith("page=2"):
            return httpx.Response(200, text=page([("百合", "18.0")]))
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(router), follow_redirects=False)
    run = R.run_due(session, root=tmp_path / "node", client=client)
    assert run["executed"][0]["status"] == "delivered"
    detail = _payload(_call_tool(
        "crawl_request_status", {"task_id": task["id"], "include_result": True}))
    assert detail["result"]["total"] == 2
    assert [r["品种"] for r in detail["result"]["rows"]] == ["玫瑰", "百合"]
    assert [r["_page"] for r in detail["result"]["rows"]] == [1, 2]


def test_crawl_request_explicit_next_selector_and_bad_values(
        session, grant, monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(spec=[{"name": "title", "selector": "title"}]),
    )
    out = _payload(_call_tool("crawl_request", {
        "target_url": "http://8.8.8.8/list", "next_selector": "a.next",
        "max_pages": 3,
    }))
    assert out.get("error") is None, out
    assert out["task"]["target_spec"]["next_selector"] == "a.next"
    assert out["task"]["target_spec"]["max_pages"] == 3

    bad = _payload(_call_tool("crawl_request", {
        "target_url": "http://8.8.8.8/list", "next_selector": "   ",
        "fields": [{"name": "title", "selector": "title"}],
    }))
    assert bad.get("error") is None
    assert "next_selector" not in bad["task"]["target_spec"]


def test_crawl_request_dry_run_probe_http_error_is_probe_failed(session, grant, monkeypatch):
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: _fake_probe(
            ok=False, stage="http", reason="http_403", status_code=403),
    )
    out = _payload(_call_tool("crawl_request", {
        "target_url": "https://example.com/blocked", "dry_run": True,
    }))
    assert out["status"] == "probe_failed"
    assert out["stage"] == "http" and out["reason"] == "http_403"
    assert out["probe"]["status_code"] == 403



def test_crawl_request_propagates_embedded_json_script_and_json_selectors(
        session, grant, monkeypatch):
    fields = [{"name": "name", "json_path": "$.name"}]
    probe = _fake_probe(
        spec=fields,
        suggested_collection={
            "mode": "json_list",
            "item_selector": "$.props.products",
            "json_script_selector": "script#__NEXT_DATA__",
            "fields": fields,
            "preview_rows": [{"name": "苹果"}],
            "row_count": 2,
        },
        json_script_selector="script#__NEXT_DATA__",
        suggested_pagination={
            "next_selector": "$.next",
            "sample_next_href": "/page?p=2",
            "text": None,
        },
    )
    monkeypatch.setattr(
        "fd_open_data_mcp.source_probe.probe_source",
        lambda *a, **k: probe,
    )

    out = _payload(_call_tool(
        "crawl_request", {"target_url": "https://example.com/catalog"}))
    assert out["status"] == "submitted"
    target = out["task"]["target_spec"]
    assert out["mode"] == "list"
    assert target["item_selector"] == "$.props.products"
    assert target["json_script_selector"] == "script#__NEXT_DATA__"
    assert target["next_selector"] == "$.next"
    assert out["task"]["extraction_spec"] == fields
    assert out["probe"]["json_script_selector"] == "script#__NEXT_DATA__"
