"""本地节点（ai-native-substrate W3）：排期人话化 + crawl_tasks 本地执行 + facet 工作卡。

三件事各自的契约，都是离线可验的：
1. ``schedule``：存 UTC cron、给人看永远带 UTC + 本地两套时钟（不丢裸 cron）。
2. ``runner``：到期判定（一次性 vs 周期）+ run-due 逐条执行 + runs.jsonl 追加账本。
3. ``workcard``：周期任务 → facet ``run-card/1``，字段满足 kernel ``validateRunCard``。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from fd_open_data_mcp.localnode import schedule as S
from fd_open_data_mcp.localnode import runner as R
from fd_open_data_mcp.localnode import workcard as W
from fd_open_data_mcp.localnode import node as N


# ── schedule ────────────────────────────────────────────────────────────────
def test_normalize_cadence_aliases_and_empty():
    assert S.normalize_cadence(None) is None
    assert S.normalize_cadence("  ") is None
    assert S.normalize_cadence("daily") == "0 22 * * *"
    assert S.normalize_cadence("HOURLY") == "17 * * * *"
    assert S.normalize_cadence("0  22 *  * *") == "0 22 * * *"
    with pytest.raises(ValueError):
        S.normalize_cadence("every day")


def test_parse_cron_rejects_bad_fields_and_normalizes_dow_7():
    with pytest.raises(ValueError):
        S.parse_cron("60 * * * *")
    with pytest.raises(ValueError):
        S.parse_cron("* * *")
    spec = S.parse_cron("0 22 * * 7")
    assert spec.dow == frozenset({0})  # 7 → 周日
    spec = S.parse_cron("0 22 * * 1-5")
    assert spec.dow == frozenset({1, 2, 3, 4, 5})


def test_next_run_daily_hourly_weekly_and_step():
    t = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)  # 周六
    assert S.next_run("daily", t) == datetime(2026, 12, 26, 22, 0, tzinfo=timezone.utc)
    # 严格大于：正好在触发点上，下一次是明天
    exact = datetime(2026, 12, 26, 22, 0, tzinfo=timezone.utc)
    assert S.next_run("daily", exact) == datetime(2026, 12, 27, 22, 0, tzinfo=timezone.utc)
    assert S.next_run("hourly", t) == datetime(2026, 12, 26, 10, 17, tzinfo=timezone.utc)
    assert S.next_run("weekly", t) == datetime(2026, 12, 27, 22, 0, tzinfo=timezone.utc)
    assert S.next_run("*/15 * * * *", datetime(2026, 12, 26, 10, 7, tzinfo=timezone.utc)) == \
        datetime(2026, 12, 26, 10, 15, tzinfo=timezone.utc)
    assert S.next_run(None, t) is None


def test_humanize_cron_always_shows_utc_and_local():
    after = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    daily = S.humanize_cron("0 22 * * *", tz="Asia/Shanghai", after=after)
    assert daily == "每天 22:00 UTC（Asia/Shanghai 次日 06:00）"
    hourly = S.humanize_cron("17 * * * *", tz="Asia/Shanghai", after=after)
    assert hourly.startswith("每小时第 17 分（Asia/Shanghai ")
    every5 = S.humanize_cron("*/5 * * * *", tz="Asia/Shanghai", after=after)
    assert every5.startswith("每 5 分钟（Asia/Shanghai ")
    weekdays = S.humanize_cron("17 8 * * 1-5", tz="Asia/Shanghai", after=after)
    assert weekdays == "工作日 08:17 UTC（Asia/Shanghai 16:17）"
    # 别名与 cron 同形
    assert S.humanize_cron("daily", tz="Asia/Shanghai", after=after) == daily
    # 展示时区就是 UTC 时不加重复后缀
    assert S.humanize_cron("0 22 * * *", tz="UTC", after=after) == "每天 22:00 UTC"
    assert S.humanize_cron(None) == "一次性（不重复）"


def test_schedule_view_shapes():
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    view = S.schedule_view("daily", now=now, tz="Asia/Shanghai")
    assert view["valid"] is True and view["tz"] == "UTC"
    assert view["cron"] == "0 22 * * *"
    assert view["next_run_utc"] == "2026-12-26T22:00:00Z"
    assert view["next_run_local"].startswith("2026-12-27T06:00:00")
    one_shot = S.schedule_view(None, now=now)
    assert one_shot["valid"] is True and one_shot["next_run_utc"] is None
    bad = S.schedule_view("nonsense", now=now)
    assert bad["valid"] is False and bad["human"].startswith("排期无效")
    assert S.cadence_with_tz("weekly") == {"cron": "0 22 * * 0", "tz": "UTC"}
    assert S.cadence_with_tz(None) is None


# ── due 判定 ─────────────────────────────────────────────────────────────────
def _fake_task(**kw):
    base = dict(id=1, owner_kind="internal", owner_id="team-a", label="demo",
                source=None, status="submitted", cadence=None, outcome=None,
                reason=None, created_at=datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc),
                updated_at=datetime(2026, 12, 26, 9, 0, tzinfo=timezone.utc))
    base.update(kw)
    return SimpleNamespace(**base)


def test_due_state_one_shot_vs_recurring():
    now = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    assert R.due_state(_fake_task(), now=now)["due"] is True
    assert R.due_state(_fake_task(status="delivered"), now=now)["due"] is False
    assert R.due_state(_fake_task(status="blocked"), now=now)["due"] is False
    assert R.due_state(_fake_task(status="running"), now=now)["due"] is False
    # 周期任务：今天 09:00 建档、daily(22:00 UTC) → 今晚 22:00 之前不到期
    rec = _fake_task(cadence="daily")
    state = R.due_state(rec, now=now)
    assert state["due"] is False and state["next_run_utc"] == "2026-12-26T22:00:00Z"
    assert R.due_state(rec, now=datetime(2026, 12, 26, 22, 1, tzinfo=timezone.utc))["due"] is True
    bad = R.due_state(_fake_task(cadence="nope"), now=now)
    assert bad["due"] is False and bad["reason"].startswith("invalid_cadence")


# ── run_due 端到端（sqlite + MockTransport）──────────────────────────────────
def _mock_client():
    import httpx

    return httpx.Client(
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text='<span id="p">99</span>')),
        follow_redirects=False)


def test_run_due_executes_one_shot_and_writes_ledger(session, tmp_path, monkeypatch):
    from fd_open_data_mcp.intake import submit_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=[{"name": "price", "selector": "#p"}], label="once")
    session.commit()
    now = datetime(2026, 12, 27, 1, 0, tzinfo=timezone.utc)

    dry = R.run_due(session, now=now, root=tmp_path / "node", dry_run=True)
    assert dry["due_count"] == 1 and dry["executed"] == []

    out = R.run_due(session, now=now, root=tmp_path / "node", client=_mock_client())
    assert out["due_count"] == 1
    rec = out["executed"][0]
    assert rec["status"] == "delivered" and rec["task_id"] == snap["id"]
    assert rec["schedule"]["human"] == "一次性（不重复）"

    row = session.get(CrawlTask, snap["id"])
    assert row.status == "delivered"
    assert R.as_utc(row.updated_at) == now  # updated_at 是手动写回的（列无 onupdate）

    ledger = (tmp_path / "node" / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger) == 1 and json.loads(ledger[0])["task_id"] == snap["id"]
    # 一次性任务跑完不再到期
    again = R.run_due(session, now=now, root=tmp_path / "node", client=_mock_client())
    assert again["due_count"] == 0


def test_run_due_recurring_waits_for_window_and_advances(session, tmp_path, monkeypatch):
    from fd_open_data_mcp.intake import submit_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    monkeypatch.setenv("FD_TEAM_STORE_DIR", str(tmp_path))
    snap = submit_crawl_task(
        session, owner_kind="internal", owner_id="team-a",
        target_spec={"url_template": "http://8.8.8.8/page"},
        extraction_spec=[{"name": "price", "selector": "#p"}],
        cadence="daily", label="recurring")
    session.commit()
    row = session.get(CrawlTask, snap["id"])
    first = S.next_run("daily", R.as_utc(row.created_at))
    assert first is not None

    # 窗口前：不到期
    before = R.run_due(session, now=first - timedelta(minutes=1),
                       root=tmp_path / "node", client=_mock_client())
    assert before["due_count"] == 0
    # 窗口内：跑，并算出下一窗口
    hit = R.run_due(session, now=first + timedelta(minutes=1),
                    root=tmp_path / "node", client=_mock_client())
    assert hit["due_count"] == 1
    rec = hit["executed"][0]
    assert rec["status"] == "delivered"
    assert rec["next_run_utc"] == S.next_run("daily", first + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    # 同一窗口重跑：不重复执行
    again = R.run_due(session, now=first + timedelta(minutes=2),
                      root=tmp_path / "node", client=_mock_client())
    assert again["due_count"] == 0


def test_run_task_local_records_exception_instead_of_raising(session, tmp_path):
    from fd_open_data_mcp.intake import submit_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    snap = submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                             target_spec={"url_template": "http://8.8.8.8/page"})
    session.commit()

    def boom(*_a, **_k):
        raise RuntimeError("network exploded")

    row = session.get(CrawlTask, snap["id"])
    rec = R.run_task_local(session, row, root=tmp_path / "node", run_crawl=boom,
                           now=datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc))
    assert rec["status"] == "failed" and "network exploded" in rec["reason"]
    records = R.read_run_records(root=tmp_path / "node")
    assert len(records) == 1 and records[0]["status"] == "failed"


# ── facet work-card ─────────────────────────────────────────────────────────
def _task_dict(**kw):
    base = {"id": 7, "owner_kind": "internal", "owner_id": "team-a", "label": "斗南报价",
            "source": None, "status": "submitted", "cadence": "daily",
            "created_at": "2026-12-26T09:00:00+00:00", "updated_at": "2026-12-26T09:00:00+00:00"}
    base.update(kw)
    return base


def test_crawl_task_card_is_valid_run_card_1():
    card = W.crawl_task_card(_task_dict(), now=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc),
                             tz="Asia/Shanghai")
    assert card["schema"] == "run-card/1"
    assert card["id"] == "fd-crawl-task-7"
    assert card["cadence"] == {"cron": "0 22 * * *", "tz": "UTC"}
    assert card["requires"] == {"kinds": ["tool"], "capabilities": ["crawl-run"]}
    assert card["input"]["arguments"] == {"owner_kind": "internal", "owner_id": "team-a", "task_id": 7}
    assert "每天 22:00 UTC（Asia/Shanghai 次日 06:00）" in card["input"]["prompt"]
    assert card["deadline"]["seconds_max"] > 0
    assert card["acceptance"][0]["kind"] in W.EVIDENCE_KINDS
    assert W.validate_card(card) == []
    # 一次性任务不进工作卡
    assert W.crawl_task_card(_task_dict(cadence=None)) is None


def test_validate_card_mirrors_kernel_rules():
    card = W.crawl_task_card(_task_dict())
    bad = dict(card, executor="host", cadence={"cron": "0 22 * * *"})
    problems = W.validate_card(bad)
    assert any("forbidden" in p for p in problems)
    assert any("deadline" in p or "tz" in p for p in problems)
    broken = dict(card, schema="run-card/0", input={"prompt": ""},
                  acceptance=[], deadline={"seconds_max": 0})
    problems = W.validate_card(broken)
    assert len(problems) >= 4


def test_render_work_cards_writes_and_cleans_stale(session, tmp_path):
    from fd_open_data_mcp.intake import submit_crawl_task

    submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                      target_spec={"url_template": "http://8.8.8.8/a"},
                      extraction_spec=[{"name": "p", "selector": "#p"}],
                      cadence="weekly", label="weekly-a")
    submit_crawl_task(session, owner_kind="internal", owner_id="team-a",
                      target_spec={"url_template": "http://8.8.8.8/b"},
                      extraction_spec=[{"name": "p", "selector": "#p"}],
                      label="one-shot")  # 一次性任务不出卡
    session.commit()
    root = tmp_path / "node"
    out = N.render_work_cards(session, root=root, now=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc))
    assert len(out["written"]) == 1 and out["cards"][0]["cadence"] == {"cron": "0 22 * * 0", "tz": "UTC"}
    # 放一张本命名空间的旧卡，再渲染一次 → 被清掉；别人的卡不动
    cards_dir = root / "work" / "cards"
    (cards_dir / "fd-crawl-task-999.json").write_text("{}")
    (cards_dir / "someone-else.json").write_text("{}")
    out2 = N.render_work_cards(session, root=root)
    assert len(out2["removed"]) == 1 and out2["removed"][0].endswith("fd-crawl-task-999.json")
    assert (cards_dir / "someone-else.json").exists()


# ── 节点目录 + CLI ──────────────────────────────────────────────────────────
def test_init_local_node_is_idempotent_and_cli_init_runs(tmp_path):
    from fd_open_data_mcp.localnode.cli import main as cli_main

    root = tmp_path / "node"
    out = N.init_local_node(root, node_id="mac-test", bind_port=8899, display_tz="Asia/Shanghai")
    assert out["created"] is True
    assert (root / "work" / "cards").is_dir() and (root / "state").is_dir()
    node = N.load_node(root)
    assert node["schema"] == N.NODE_SCHEMA and node["node_id"] == "mac-test"
    assert node["mcp"]["port"] == 8899 and node["scheduler"]["cron_tz"] == "UTC"
    again = N.init_local_node(root, node_id="other")
    assert again["created"] is False and again["node"]["node_id"] == "mac-test"
    forced = N.init_local_node(root, node_id="other", force=True)
    assert forced["created"] is True and forced["node"]["node_id"] == "other"

    assert cli_main(["init", "--root", str(tmp_path / "node2"), "--node-id", "cli-node"]) == 0
    assert N.load_node(tmp_path / "node2")["node_id"] == "cli-node"
    assert cli_main(["show", "--root", str(tmp_path / "node2")]) == 0
    assert cli_main(["show", "--root", str(tmp_path / "missing")]) == 1


def test_run_due_cli_accepts_watch_interval():
    from fd_open_data_mcp.localnode import cli

    args = cli.build_parser().parse_args(
        ["run-due", "--watch", "--interval-seconds", "7", "--root", "/tmp/node"])
    assert args.watch is True and args.interval_seconds == 7
    assert args.command == "run-due"