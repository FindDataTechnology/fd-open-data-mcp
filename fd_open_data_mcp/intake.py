"""Self-serve crawl intake surface (crawl-intake 7.1 / 7.3).

对外的「提交 + 查看」两个动作，全部按 owner 作用域：owner 只看得到自己的
任务，跨 owner 取详情被拒。真正的身份解析（把请求变成 owner_kind/owner_id）
在各产品线适配器里做，本模块只收已解析的 owner。

MCP/CLI 注册与鉴权接线在其所在产品面；这里给出与传输无关的纯函数，便于
各面复用同一 owner 作用域语义。
"""
from __future__ import annotations

from fd_open_data_mcp.custody import submit_task, resolve_custody


def submit_crawl_task(session, *, owner_kind: str, owner_id: str,
                      target_spec: dict, extraction_spec=None, cadence=None,
                      source=None, label=None) -> dict:
    """提交一条 CrawlTask，返回其可读快照（含是否被安全闸拒）。"""
    task, profile = submit_task(
        session, owner_kind=owner_kind, owner_id=owner_id,
        target_spec=target_spec, extraction_spec=extraction_spec,
        cadence=cadence, source=source, label=label,
    )
    snap = task.toDict()
    snap["destination"] = profile.destination
    snap["payer"] = profile.payer
    return snap


def list_crawl_tasks(session, *, owner_kind: str, owner_id: str,
                     limit: int = 50) -> list[dict]:
    """列出某 owner 自己的任务（按创建时间倒序）。"""
    from fd_open_data_mcp.models import CrawlTask

    rows = (session.query(CrawlTask)
            .filter(CrawlTask.owner_kind == owner_kind,
                    CrawlTask.owner_id == owner_id)
            .order_by(CrawlTask.created_at.desc())
            .limit(limit).all())
    return [r.toDict() for r in rows]


def get_crawl_task(session, *, owner_kind: str, owner_id: str,
                   task_id: int) -> dict | None:
    """取单条任务详情；不属于该 owner 返回 None（上层据此拒 403，不区分
    「不存在」与「无权看」，避免探测他人任务是否存在）。"""
    from fd_open_data_mcp.models import CrawlTask

    row = session.get(CrawlTask, task_id)
    if row is None or row.owner_kind != owner_kind or row.owner_id != owner_id:
        return None
    return row.toDict()
