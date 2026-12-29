"""本地 crawl_tasks 执行器（ai-native-substrate W3）。

在 FACET work 的模型里，这台机器是 **executor node**：FACET 管排期/租约/账本，
节点按 ``cadence``（UTC cron）把到期的 ``CrawlTask`` 挑出来执行。本模块就是
「确定性 executor」本身，不依赖 facet 进程也能跑（cron / launchd / facet work
tick 三种宿主共用同一份 due 判定与账本）：

- 一次性任务（``cadence`` 为空）：``status == 'submitted'`` 即到期，成功一次后
  不再到期（``delivered``）；失败也不重跑（一次性语义）。
- 周期任务：``next_run(cron, after=max(created_at, updated_at)) <= now`` 即到期；
  ``blocked`` / ``rejected`` / ``running`` 跳过；失败的周期任务到下一个窗口再试。
- 每次执行都往 ``<node_root>/runs.jsonl`` 追加一行（append-only 账本，与 facet
  work ledger 同构：执行了就留痕，不因进程崩溃丢行）。

本模块只碰本地节点目录与 DB；网络出口走 ``intake.run_crawl_task`` 既有的安全闸。
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from fd_open_data_mcp.localnode.schedule import (
    as_utc,
    normalize_cadence,
    next_run,
    schedule_view,
)

DEFAULT_NODE_ROOT = "~/.finddata/node"
NODE_ROOT_ENV = "FD_LOCAL_NODE_ROOT"
RUNS_LEDGER_NAME = "runs.jsonl"

#: 不会进入「到期」判断的任务状态：安全闸拒绝的、跑着的。
_SKIP_STATUSES = ("blocked", "rejected", "running")


def node_root(root=None) -> Path:
    raw = root if root is not None else (os.environ.get(NODE_ROOT_ENV) or DEFAULT_NODE_ROOT)
    return Path(raw).expanduser()


def runs_ledger_path(root=None) -> Path:
    return node_root(root) / RUNS_LEDGER_NAME


def append_run_record(record: dict, *, root=None) -> Path:
    path = runs_ledger_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True, default=str) + "\n")
    return path


def read_run_records(*, root=None, limit: int = 100) -> list[dict]:
    path = runs_ledger_path(root)
    if not path.exists():
        return []
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    tail = lines[-max(1, int(limit)):]
    return [json.loads(ln) for ln in tail]


def _iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _due_anchor(task) -> datetime:
    """周期任务的「上次到点」基准：created_at 与 updated_at 取较大者。

    ``CrawlTask.updated_at`` 没有 onupdate，由 ``run_task_local`` 在每次执行后
    显式写回 ``now``——所以「刚跑过」的任务不会在同一窗口里被重复触发。
    """
    created = as_utc(getattr(task, "created_at", None)) or datetime(1970, 1, 1, tzinfo=timezone.utc)
    updated = as_utc(getattr(task, "updated_at", None)) or created
    return max(created, updated)


def due_state(task, *, now=None) -> dict:
    """一条任务现在该不该跑：``{due, reason, cadence, next_run_utc}``（纯判定）。"""
    now_utc = as_utc(now) or datetime.now(timezone.utc)
    status = getattr(task, "status", None)
    raw_cadence = getattr(task, "cadence", None)
    stripped = raw_cadence.strip() if isinstance(raw_cadence, str) else ""
    if status in _SKIP_STATUSES:
        return {"due": False, "reason": f"status:{status}", "cadence": stripped or None,
                "next_run_utc": None}
    if not stripped:
        due = status == "submitted"
        return {"due": due, "reason": "one-shot" if due else f"one-shot:{status}",
                "cadence": None, "next_run_utc": None}
    try:
        expr = normalize_cadence(stripped)
    except ValueError as exc:
        return {"due": False, "reason": f"invalid_cadence: {exc}", "cadence": stripped,
                "next_run_utc": None}
    nxt = next_run(expr, _due_anchor(task))
    due = nxt is not None and nxt <= now_utc
    return {"due": due, "reason": "cadence_due" if due else "not_due", "cadence": expr,
            "next_run_utc": _iso_z(nxt)}


def task_view(task, *, now=None, tz: str | None = None) -> dict:
    """一条任务的可展示视图：原字段 + 排期三件套 + due 判定。"""
    snap = task.toDict() if hasattr(task, "toDict") else dict(task)
    state = due_state(task, now=now)
    view = schedule_view(getattr(task, "cadence", None), now=now, tz=tz)
    snap["schedule"] = view
    snap["due"] = state
    return snap


def list_due_tasks(session, *, now=None, owner_kind: str | None = None,
                   owner_id: str | None = None, tz: str | None = None) -> list[dict]:
    """列出所有到期任务（按 id 升序，稳定顺序便于测试与账本比对）。"""
    from fd_open_data_mcp.models import CrawlTask

    q = session.query(CrawlTask)
    if owner_kind:
        q = q.filter(CrawlTask.owner_kind == owner_kind)
    if owner_id:
        q = q.filter(CrawlTask.owner_id == owner_id)
    out = []
    for row in q.order_by(CrawlTask.id).all():
        if due_state(row, now=now)["due"]:
            out.append(task_view(row, now=now, tz=tz))
    return out


def list_tasks_with_schedule(session, *, now=None, owner_kind: str | None = None,
                             owner_id: str | None = None, tz: str | None = None) -> list[dict]:
    """全部任务的可展示视图（含未到期的）——给 CLI ``schedule`` 与看板用。"""
    from fd_open_data_mcp.models import CrawlTask

    q = session.query(CrawlTask)
    if owner_kind:
        q = q.filter(CrawlTask.owner_kind == owner_kind)
    if owner_id:
        q = q.filter(CrawlTask.owner_id == owner_id)
    return [task_view(row, now=now, tz=tz) for row in q.order_by(CrawlTask.id).all()]


def run_task_local(session, task, *, client=None, proxy_client=None, now=None,
                   root=None, run_crawl=None) -> dict:
    """在本节点执行一条 CrawlTask，写账本并返回账本行（含 ``result``）。

    ``run_crawl`` 只给测试注入用（默认 ``intake.run_crawl_task``）。任何异常都
    会被记成 ``status=failed`` 的账本行——账本不能缺行，也不能把整个 run-due
    循环打断。
    """
    from fd_open_data_mcp.intake import run_crawl_task
    from fd_open_data_mcp.models import CrawlTask

    task_id = task.id
    now_utc = as_utc(now) or datetime.now(timezone.utc)
    started = time.monotonic()
    runner = run_crawl or run_crawl_task
    try:
        result = runner(session, task_id, client=client, proxy_client=proxy_client)
        if not isinstance(result, dict):
            result = {"status": "failed", "reason": "executor returned non-dict"}
    except Exception as exc:  # noqa: BLE001 — 账本必须落行，失败不外抛
        session.rollback()
        result = {"status": "failed", "reason": f"exception: {exc}"}

    row = session.get(CrawlTask, task_id)
    if row is not None:
        # 执行器异常（未走到 run_crawl_task 的失败分支）时兜底落 failed，
        # 避免任务停在 submitted/running 让用户和周期调度都误判。
        if result.get("status") == "failed" and row.status not in ("failed", "blocked", "rejected"):
            row.status = "failed"
            row.outcome = "runner_error"
            row.reason = result.get("reason")
        # CrawlTask.updated_at 没有 onupdate：周期任务的「上次运行」基准靠这里写。
        row.updated_at = now_utc
        session.commit()

    delivery = result.get("delivery") if isinstance(result.get("delivery"), dict) else {}
    record = {
        "ts": _iso_z(now_utc),
        "task_id": task_id,
        "owner_kind": getattr(row, "owner_kind", None),
        "owner_id": getattr(row, "owner_id", None),
        "label": getattr(row, "label", None),
        "cadence": getattr(row, "cadence", None),
        "schedule": schedule_view(getattr(row, "cadence", None), now=now_utc),
        "status": result.get("status"),
        "outcome": result.get("outcome") or (getattr(row, "outcome", None) if row else None),
        "reason": result.get("reason") or (getattr(row, "reason", None) if row else None),
        # intake.run_crawl_task 的 delivery 用 rows_written（custody.finalize_delivery）；
        # 测试/旧形状用 rows。两者都认，账本里的 rows 才不会是 null。
        "rows": delivery["rows"] if "rows" in delivery else delivery.get("rows_written"),
        "duration_ms": int((time.monotonic() - started) * 1000),
        "next_run_utc": None,
    }
    if row is not None and (getattr(row, "cadence", None) or "").strip():
        try:
            nxt = next_run(row.cadence, _due_anchor(row))
        except ValueError:
            nxt = None
        record["next_run_utc"] = _iso_z(nxt)
    append_run_record(record, root=root)
    try:
        from fd_open_data_mcp.metrics import emit_event

        emit_event(
            "crawl.run",
            task_id=task_id,
            status=record["status"],
            outcome=record["outcome"],
            reason=record["reason"],
            owner_kind=record["owner_kind"],
            owner_id=record["owner_id"],
            duration_ms=record["duration_ms"],
        )
    except Exception:  # noqa: BLE001 — 事件只是可观测性，永不打断执行
        pass
    return {**record, "result": result}


def run_due(session, *, now=None, owner_kind: str | None = None,
            owner_id: str | None = None, client=None, proxy_client=None,
            root=None, dry_run: bool = False, run_crawl=None,
            tz: str | None = None) -> dict:
    """执行所有到期任务：逐条 ``run_task_local``，每条单独提交。

    返回 ``{"now", "due_count", "due": [...], "executed": [...], "ledger"}``。
    """
    from fd_open_data_mcp.models import CrawlTask

    now_utc = as_utc(now) or datetime.now(timezone.utc)
    due = list_due_tasks(session, now=now_utc, owner_kind=owner_kind,
                         owner_id=owner_id, tz=tz)
    executed: list[dict] = []
    if not dry_run:
        for item in due:
            row = session.get(CrawlTask, item["id"])
            if row is None:
                continue
            executed.append(run_task_local(
                session, row, client=client, proxy_client=proxy_client,
                now=now_utc, root=root, run_crawl=run_crawl))
    return {
        "now": _iso_z(now_utc),
        "due_count": len(due),
        "due": due,
        "executed": executed,
        "dry_run": bool(dry_run),
        "ledger": str(runs_ledger_path(root)),
    }


def run_forever(session_factory, *, interval_seconds: int = 15,
                max_cycles: int | None = None, stop_event=None,
                sleep=None, on_cycle=None, **run_due_kwargs) -> dict:
    """常驻轮询模式：每个周期新建独立 session 调 ``run_due``。

    供云平台托管 runner（K8s Deployment）使用：进程不依赖用户本机；
    单周期异常不会打断循环，下一周期继续扫到期任务。``max_cycles`` /
    ``sleep`` / ``stop_event`` 仅用于测试与优雅停机。
    """
    if sleep is None:
        sleep = time.sleep
    cycles = 0
    total_executed = 0
    last_error = None
    while max_cycles is None or cycles < max_cycles:
        if stop_event is not None and stop_event.is_set():
            break
        cycles += 1
        session = session_factory()
        try:
            out = run_due(session, **run_due_kwargs)
            last_error = None
        except Exception as exc:  # noqa: BLE001 — 常驻循环不能因单周期异常退出
            try:
                session.rollback()
            except Exception:  # noqa: BLE001
                pass
            last_error = f"{type(exc).__name__}: {exc}"
            out = {
                "now": _iso_z(datetime.now(timezone.utc)),
                "due_count": 0,
                "due": [],
                "executed": [],
                "dry_run": bool(run_due_kwargs.get("dry_run")),
                "ledger": str(runs_ledger_path(run_due_kwargs.get("root"))),
                "error": last_error,
            }
        finally:
            session.close()
        total_executed += len(out.get("executed") or [])
        if on_cycle is not None:
            on_cycle(out)
        if max_cycles is not None and cycles >= max_cycles:
            break
        if stop_event is not None:
            if stop_event.wait(interval_seconds):
                break
        else:
            sleep(interval_seconds)
    return {"cycles": cycles, "executed": total_executed, "last_error": last_error}