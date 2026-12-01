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
