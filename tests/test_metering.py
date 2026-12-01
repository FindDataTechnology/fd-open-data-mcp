"""Delivery + usage finalization (crawl-intake 5.1/5.2)."""
from __future__ import annotations

from fd_open_data_mcp.custody import submit_task, finalize_delivery, build_usage_event
from fd_open_data_mcp.models import CrawlTask


def test_finalize_internal_delivers_and_records(session, tmp_path, monkeypatch):
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    task, _ = submit_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": "https://example.com"})
    session.commit()

    res = finalize_delivery(session, task.id, [{"v": 1}, {"v": 2}],
                            bytes_written=42, duration_ms=10, outcome="ok")
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "delivered" and row.outcome == "ok"
    assert res["delivery"]["rows_written"] == 2
    assert res["usage"]["payer"] == "none"
    assert res["usage"]["rows"] == 2


def test_finalize_wire_delivers_to_cell(session, tmp_path, monkeypatch):
    monkeypatch.setenv("FD_CELL_DATA_ROOT", str(tmp_path / "cells"))
    task, _ = submit_task(session, owner_kind="wire", owner_id="c42",
                          target_spec={"url_template": "https://example.com"})
    session.commit()
    res = finalize_delivery(session, task.id, [{"v": 1}])
    session.commit()
    row = session.get(CrawlTask, task.id)
    assert row.status == "delivered"
    assert res["delivery"]["destination"] == "cell:c42"
    assert res["usage"]["payer"] == "wire"
    assert (tmp_path / "cells" / "c42" / f"task-{task.id}.jsonl").exists()


def test_build_usage_event_shape():
    ev = build_usage_event(owner_kind="internal", owner_id="t", task_id=3,
                           rows=5, bytes_written=100, duration_ms=9, outcome="ok")
    assert ev == {"owner_kind": "internal", "owner_id": "t", "task_id": 3,
                  "rows": 5, "bytes": 100, "duration_ms": 9, "outcome": "ok"}


def test_delivery_persists_rows_and_is_readable(session, tmp_path, monkeypatch):
    from fd_open_data_mcp.intake import read_crawl_result
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    task, _ = submit_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": "https://example.com"})
    session.commit()
    finalize_delivery(session, task.id, [{"v": 1}, {"v": 2}, {"v": 3}])
    session.commit()

    out = read_crawl_result(session, owner_kind="internal", owner_id="team-a",
                            task_id=task.id, limit=2, offset=1)
    assert out["status"] == "delivered" and out["total"] == 3
    assert out["rows"] == [{"v": 2}, {"v": 3}]
    # 跨 owner 读取被拒
    assert read_crawl_result(session, owner_kind="internal", owner_id="team-b",
                             task_id=task.id)["status"] == "not_found"
