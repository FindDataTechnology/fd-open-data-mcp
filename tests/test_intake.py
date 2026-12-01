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
