"""Intake surface owner-scoping (crawl-intake 7.1/7.3)."""
from __future__ import annotations

from fd_open_data_mcp.intake import (
    submit_crawl_task, list_crawl_tasks, get_crawl_task,
)


def test_submit_and_list_owner_scoped(session):
    submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                      target_spec={"url_template": "https://example.com/a"})
    submit_crawl_task(session, owner_kind="internal", owner_id="team-b",
                      target_spec={"url_template": "https://example.com/b"})
    session.commit()

    a = list_crawl_tasks(session, owner_kind="internal", owner_id="team-a")
    b = list_crawl_tasks(session, owner_kind="internal", owner_id="team-b")
    assert len(a) == 1 and len(b) == 1

    task_a = a[0]["id"]
    assert get_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          task_id=task_a) is not None
    # 跨 owner 取详情返回 None
    assert get_crawl_task(session, owner_kind="internal", owner_id="team-b",
                          task_id=task_a) is None


def test_submit_blocked_target_visible_to_owner(session):
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://127.0.0.1/secret"})
    session.commit()
    assert snap["status"] == "blocked"
    assert snap["reason"].startswith("ssrf")
    assert snap["destination"] == "team:team-a"


def test_authorize_source_use_fail_closed():
    from fd_open_data_mcp.intake import authorize_source_use
    assert authorize_source_use("operator", "x", "cn-stats", None) is True
    assert authorize_source_use("internal", "team-a", "cn-stats", None) is True
    assert authorize_source_use("wire", "c42", "cn-stats", None) is False
    assert authorize_source_use("wire", "c42", "cn-stats", ["cn-stats"]) is True
    assert authorize_source_use("yizuo", "u7", "cn-stats", ["other"]) is False


def test_harness_export_maps_to_task_args():
    from fd_open_data_mcp.intake import task_from_harness_export
    args = task_from_harness_export(
        {"label": "demo", "source_url": "https://data.example.com/x",
         "functions": [{"columns": [{"name": "gdp"}, {"name": "cpi"}, {"name": "gdp"}]}]},
        owner_kind="internal", owner_id="team-a")
    assert args["target_spec"]["url_template"] == "https://data.example.com/x"
    names = [f["name"] for f in args["extraction_spec"]]
    assert names == ["gdp", "cpi"]  # 去重、保序


def test_harness_export_requires_url():
    from fd_open_data_mcp.intake import task_from_harness_export
    import pytest
    with pytest.raises(ValueError):
        task_from_harness_export({}, owner_kind="internal", owner_id="t")


def test_byo_code_internal_only():
    from fd_open_data_mcp.intake import assert_byo_allowed
    import pytest
    assert_byo_allowed("internal")  # 放行
    with pytest.raises(PermissionError):
        assert_byo_allowed("wire")
    with pytest.raises(PermissionError):
        assert_byo_allowed("yizuo")


def test_run_crawl_task_b_tier_end_to_end(session, tmp_path, monkeypatch):
    import httpx
    from fd_open_data_mcp.intake import run_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    spec = [{"name": "price", "selector": "#p"}]
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=spec)
    session.commit()

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text='<span id="p">99</span>')),
        follow_redirects=False)
    out = run_crawl_task(session, snap["id"], client=client)
    session.commit()
    assert out["status"] == "delivered"
    row = session.get(CrawlTask, snap["id"])
    assert row.status == "delivered"
    written = (tmp_path / "team-a" / f"task-{snap['id']}.jsonl").read_text()
    assert "99" in written


def test_run_crawl_task_blocked_short_circuits(session):
    from fd_open_data_mcp.intake import run_crawl_task
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://127.0.0.1/x"})
    session.commit()
    out = run_crawl_task(session, snap["id"])
    assert out["status"] == "blocked"


def test_run_crawl_task_a_tier_delegates(session):
    from fd_open_data_mcp.intake import run_crawl_task
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={}, source="cn-stats")
    session.commit()
    out = run_crawl_task(session, snap["id"])
    assert out["status"] == "delegated_to_source_scheduler"


def test_missing_extraction_spec_rejected_at_intake(session):
    from fd_open_data_mcp.intake import run_crawl_task
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://8.8.8.8/page"})
    session.commit()
    assert snap["status"] == "blocked"
    assert snap["reason"].startswith("extraction")
    # 准入已拒：执行面短路返回 blocked，绝不抛未捕获 ValueError
    out = run_crawl_task(session, snap["id"])
    assert out["status"] == "blocked"


def test_run_legacy_task_without_extraction_marks_failed(session):
    """存量行在本闸之前已准入：执行前兜底，落 failed 而不是抛穿。"""
    from fd_open_data_mcp.intake import run_crawl_task
    from fd_open_data_mcp.models import CrawlTask
    task = CrawlTask(
        owner_kind="internal", owner_id="team-a", source=None,
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=None, destination="team:team-a", payer="none",
        status="submitted")
    session.add(task)
    session.flush()
    out = run_crawl_task(session, task.id)
    assert out["status"] == "failed"
    assert out["reason"].startswith("extraction")
    assert session.get(CrawlTask, task.id).status == "failed"
# ── B 档准入：被拒目标零请求、零运行；交付后生命周期按 owner 可见 ─────────────
def test_blocked_b_tier_creates_no_run(session):
    from fd_open_data_mcp.models import CrawlRun, PendingRun

    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://169.254.169.254/latest/meta-data/"})
    session.commit()
    assert snap["status"] == "blocked"
    assert snap["safety_verdict"]["reason"].startswith("ssrf")
    assert session.query(CrawlRun).count() == 0
    assert session.query(PendingRun).count() == 0


def test_b_tier_delivery_lifecycle_owner_scoped(session, tmp_path, monkeypatch):
    import httpx
    from fd_open_data_mcp.intake import run_crawl_task

    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=[{"name": "p", "selector": "#p"}])
    session.commit()

    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text='<span id="p">7</span>')),
        follow_redirects=False)
    out = run_crawl_task(session, snap["id"], client=client)
    session.commit()
    assert out["status"] == "delivered"

    seen = get_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          task_id=snap["id"])
    assert seen["status"] == "delivered" and seen["outcome"] == "ok"
    # 交付后跨 owner 仍不可见
    assert get_crawl_task(session, owner_kind="internal", owner_id="team-b",
                          task_id=snap["id"]) is None
