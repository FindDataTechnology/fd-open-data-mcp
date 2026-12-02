"""Custody 接点自检（self-serve-crawl-intake 1.3）.

证：三类 owner resolve 到对的 (destination, payer)；未知 kind 拒绝；internal
适配器能提交一条任务并投递到团队 store、记一条免费用量；不同 owner 落不同目录
（跨 owner 不混）。
"""
from __future__ import annotations

import pytest

from fd_open_data_mcp.custody import (
    resolve_custody, adapter_for, submit_task, InternalAdapter,
)
from fd_open_data_mcp.models import CrawlTask


def test_resolve_three_kinds():
    assert resolve_custody("wire", "c42").destination == "cell:c42"
    assert resolve_custody("wire", "c42").payer == "wire"
    assert resolve_custody("yizuo", "u7").destination == "sandbox:u7"
    assert resolve_custody("yizuo", "u7").payer == "wanxing"
    assert resolve_custody("internal", "team-a").destination == "team:team-a"
    assert resolve_custody("internal", "team-a").payer == "none"


def test_unknown_kind_and_missing_id():
    with pytest.raises(ValueError):
        resolve_custody("nobody", "x")
    with pytest.raises(ValueError):
        resolve_custody("internal", "")


def test_submit_records_row_with_custody(session):
    task, profile = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "https://example.com/x"},
        extraction_spec=[{"name": "v", "selector": ".v", "attr": "text"}],
        label="demo",
    )
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.owner_kind == "internal"
    assert row.destination == "team:team-a"
    assert row.payer == "none"
    assert row.status == "submitted"
    assert row.target_spec["url_template"].startswith("https://")


def test_internal_deliver_and_usage(session, tmp_path, monkeypatch):
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    task, profile = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "https://example.com"},
    )
    session.commit()

    adapter = adapter_for("internal")
    assert isinstance(adapter, InternalAdapter)
    res = adapter.deliver(profile, task.id, [{"a": 1}, {"a": 2}])
    assert res["rows_written"] == 2
    written = (tmp_path / "team-a" / f"task-{task.id}.jsonl").read_text()
    assert written.count("\n") == 2

    usage = adapter.record_usage(profile, {"rows": 2, "outcome": "ok"})
    assert usage["payer"] == "none"


def test_cross_owner_store_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    a = resolve_custody("internal", "team-a")
    b = resolve_custody("internal", "team-b")
    adapter = adapter_for("internal")
    ra = adapter.deliver(a, 1, [{"x": 1}])
    rb = adapter.deliver(b, 1, [{"x": 1}])
    assert ra["path"] != rb["path"]
    assert "team-a" in ra["path"] and "team-b" in rb["path"]


def test_wire_and_yizuo_deliver_to_their_roots(tmp_path, monkeypatch):
    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path / "cells"))
    monkeypatch.setenv("FD_SANDBOX_ROOT", str(tmp_path / "sandbox"))
    w = adapter_for("wire")
    rw = w.deliver(resolve_custody("wire", "c42"), 1, [{"v": 1}])
    assert (tmp_path / "cells" / "c42" / "task-1.jsonl").exists()
    assert rw["destination"] == "cell:c42"
    assert w.record_usage(resolve_custody("wire", "c42"), {"rows": 1})["payer"] == "wire"

    y = adapter_for("yizuo")
    y.deliver(resolve_custody("yizuo", "u7"), 2, [{"v": 2}])
    assert (tmp_path / "sandbox" / "u7" / "task-2.jsonl").exists()


def test_submit_blocks_bad_scheme(session):
    task, _ = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "file:///etc/passwd"},
    )
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "blocked" and row.reason == "scheme"
    assert row.safety_verdict["ok"] is False


def test_submit_blocks_literal_private_ip(session):
    task, _ = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://169.254.169.254/latest"},
    )
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "blocked" and row.reason.startswith("ssrf")


def test_submit_allows_domain_deferring_resolution(session):
    task, _ = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "https://example.com/data"},
        extraction_spec=[{"name": "v", "selector": ".v"}],
    )
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "submitted"
    assert row.safety_verdict["deferred_resolution"] is True


def test_submit_a_tier_skips_target_gate(session):
    task, _ = submit_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={}, source="cn-stats",
    )
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "submitted" and row.source == "cn-stats"
