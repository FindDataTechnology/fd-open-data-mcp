"""B-tier capability switch (self-serve-crawl-intake 7.4).

证：默认关闭；关闭后新 B 档提交被拒（带机器可读类别），存量行不删不改；
按 owner/产品线灰度；A 档不受开关影响。
"""
from __future__ import annotations

import pytest

from fd_open_data_mcp.custody import (
    submit_task, b_tier_enabled, B_TIER_FLAG_ENV,
)
from fd_open_data_mcp.intake import submit_crawl_task, list_crawl_tasks, get_crawl_task

# B 档准入要求结构可用的抽取规格（crawl-intake D3）；本组只测开关。
SPEC = [{"name": "price", "selector": "#price"}]


def test_switch_grammar():
    assert b_tier_enabled("wire", "c42", "") is False          # 默认关
    assert b_tier_enabled("wire", "c42", "off") is False
    assert b_tier_enabled("wire", "c42", "1") is True
    assert b_tier_enabled("wire", "c42", "wire") is True       # 整条产品线
    assert b_tier_enabled("wire", "c42", "wire:c42") is True   # 单个 owner
    assert b_tier_enabled("wire", "c99", "wire:c42") is False
    assert b_tier_enabled("internal", "team-a", "wire") is False


def test_default_off_rejects_new_b_tier(session, monkeypatch):
    monkeypatch.delenv(B_TIER_FLAG_ENV, raising=False)
    with pytest.raises(PermissionError) as exc:
        submit_task(session, owner_kind="internal", owner_id="team-a",
                    target_spec={"url_template": "https://example.com/x"})
    assert str(exc.value).startswith("b-tier:disabled")


def test_off_leaves_existing_rows_untouched(session, monkeypatch):
    monkeypatch.setenv(B_TIER_FLAG_ENV, "all")
    task, _ = submit_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": "https://example.com/x"},
                          extraction_spec=SPEC)
    session.commit()
    existing_id = task.id

    monkeypatch.delenv(B_TIER_FLAG_ENV, raising=False)
    # 存量可读、状态不变
    snap = get_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          task_id=existing_id)
    assert snap is not None and snap["status"] == "submitted"
    assert len(list_crawl_tasks(session, owner_kind="internal",
                                owner_id="team-a")) == 1
    # 新提交被拒，且不产生新行
    with pytest.raises(PermissionError):
        submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": "https://example.com/y"})
    assert len(list_crawl_tasks(session, owner_kind="internal",
                                owner_id="team-a")) == 1


def test_off_still_runs_previously_accepted_task(session, tmp_path, monkeypatch):
    """开关只挡新提交，不挡存量任务的执行（回滚保留在途工作）。"""
    import httpx
    from fd_open_data_mcp.intake import run_crawl_task

    monkeypatch.setenv(B_TIER_FLAG_ENV, "all")
    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    snap = submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                             target_spec={"url_template": "http://8.8.8.8/page"},
                             extraction_spec=SPEC)
    session.commit()

    monkeypatch.delenv(B_TIER_FLAG_ENV, raising=False)
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text='<span id="price">42</span>')),
        follow_redirects=False)
    out = run_crawl_task(session, snap["id"], client=client)
    session.commit()
    assert out["status"] == "delivered"
    assert "42" in (tmp_path / "team-a" / f"task-{snap['id']}.jsonl").read_text()


def test_on_admits_as_before(session, monkeypatch):
    monkeypatch.setenv(B_TIER_FLAG_ENV, "all")
    snap = submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                             target_spec={"url_template": "https://example.com/x"},
                             extraction_spec=SPEC)
    assert snap["status"] == "submitted"


def test_per_owner_scoping(session, monkeypatch):
    monkeypatch.setenv(B_TIER_FLAG_ENV, "wire:c42")
    ok = submit_crawl_task(session, owner_kind="wire", owner_id="c42",
                           target_spec={"url_template": "https://example.com/x"},
                           extraction_spec=SPEC)
    assert ok["status"] == "submitted"
    with pytest.raises(PermissionError):
        submit_crawl_task(session, owner_kind="wire", owner_id="c99",
                          target_spec={"url_template": "https://example.com/x"},
                          extraction_spec=SPEC)


def test_per_product_line_scoping(session, monkeypatch):
    monkeypatch.setenv(B_TIER_FLAG_ENV, "wire")
    assert submit_crawl_task(
        session, owner_kind="wire", owner_id="c1",
        target_spec={"url_template": "https://example.com/a"},
        extraction_spec=SPEC)["status"] == "submitted"
    with pytest.raises(PermissionError):
        submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                          target_spec={"url_template": "https://example.com/b"},
                          extraction_spec=SPEC)


def test_a_tier_unaffected_when_off(session, monkeypatch):
    monkeypatch.delenv(B_TIER_FLAG_ENV, raising=False)
    snap = submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                             target_spec={}, source="cn-stats")
    assert snap["status"] == "submitted"
