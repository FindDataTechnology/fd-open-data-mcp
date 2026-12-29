"""Self-serve crawl intake surface (crawl-intake 7.1 / 7.3).

对外的「提交 + 查看」两个动作，全部按 owner 作用域：owner 只看得到自己的
任务，跨 owner 取详情被拒。真正的身份解析（把请求变成 owner_kind/owner_id）
在各产品线适配器里做，本模块只收已解析的 owner。

MCP/CLI 注册与鉴权接线在其所在产品面；这里给出与传输无关的纯函数，便于
各面复用同一 owner 作用域语义。
"""
from __future__ import annotations

import os

from fd_open_data_mcp.custody import submit_task, resolve_custody

#: The tenant(s) this process serves. A shared bearer carries no caller
#: identity, so the deployment pins the allowed owners here; the tools reject
#: any owner argument outside the set (fail-closed when unset — never "any
#: owner"). ``FD_INTAKE_OWNER_IDS`` is a comma-separated ``kind:id`` list
#: (one process can serve several operators of the same line); the single
#: ``FD_INTAKE_OWNER_KIND``/``FD_INTAKE_OWNER_ID`` pair is also honoured.
INTAKE_OWNER_IDS_ENV = "FD_INTAKE_OWNER_IDS"
INTAKE_OWNER_KIND_ENV = "FD_INTAKE_OWNER_KIND"
INTAKE_OWNER_ID_ENV = "FD_INTAKE_OWNER_ID"


class OwnerIdentityError(PermissionError):
    """The requested owner is not among the identities this process allows."""


def _configured_owners() -> set[tuple[str, str]]:
    allowed: set[tuple[str, str]] = set()
    raw = os.environ.get(INTAKE_OWNER_IDS_ENV, "")
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        kind, sep, owner_id = item.partition(":")
        if not sep or not kind.strip() or not owner_id.strip():
            raise OwnerIdentityError(
                f"malformed {INTAKE_OWNER_IDS_ENV} entry {item!r} (want kind:id)"
            )
        allowed.add((kind.strip(), owner_id.strip()))
    cfg_kind = os.environ.get(INTAKE_OWNER_KIND_ENV, "").strip()
    cfg_id = os.environ.get(INTAKE_OWNER_ID_ENV, "").strip()
    if cfg_kind and cfg_id:
        allowed.add((cfg_kind, cfg_id))
    return allowed


def resolve_intake_owner(owner_kind: str, owner_id: str) -> tuple[str, str]:
    """Bind a caller-supplied owner to the configured allow-list.

    ``FD_INTAKE_OWNER_IDS`` is a comma-separated ``kind:id`` allow-list (each
    item matched exactly; ``kind`` is a single value per item). It exists so
    one process can serve several operators of the same line — notably the
    internal crawl probes ``internal/{acceptance,livecrawl,calltest}`` that
    already own rows in the live DB. An empty/unset list falls back to the
    single ``FD_INTAKE_OWNER_KIND``/``FD_INTAKE_OWNER_ID`` pair; if neither is
    configured the call fails closed. Returns ``(owner_kind, owner_id)`` when
    allowed, raises :class:`OwnerIdentityError` otherwise.
    """
    allowed = _configured_owners()
    if not allowed:
        raise OwnerIdentityError(
            "intake owner identity is not configured; set "
            f"{INTAKE_OWNER_IDS_ENV} (kind:id,...) or "
            f"{INTAKE_OWNER_KIND_ENV}/{INTAKE_OWNER_ID_ENV} on this deployment"
        )
    if (owner_kind, owner_id) not in allowed:
        raise OwnerIdentityError(
            "owner does not match the configured intake identity"
        )
    return owner_kind, owner_id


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

    limit = max(1, min(int(limit), 1000))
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


def read_crawl_result(session, *, owner_kind: str, owner_id: str,
                      task_id: int, limit: int = 100, offset: int = 0) -> dict:
    """读取一条 CrawlTask 的抓取产出（owner 作用域、分页）。

    任务不属于该 owner 返回 ``{"status": "not_found"}``。仅 delivered 任务有行。
    这是抓取数据的「调用面」：数据在交付时已落 ``crawl_result_rows``，重启不失。
    """
    from fd_open_data_mcp.models import CrawlTask, CrawlResultRow

    task = session.get(CrawlTask, task_id)
    if task is None or task.owner_kind != owner_kind or task.owner_id != owner_id:
        return {"status": "not_found"}
    limit = max(0, min(int(limit), 1000))
    offset = max(0, int(offset))
    q = (session.query(CrawlResultRow)
         .filter(CrawlResultRow.task_id == task_id)
         .order_by(CrawlResultRow.seq))
    total = q.count()
    rows = q.offset(offset).limit(limit).all()
    return {"status": task.status, "task_id": task_id, "total": total,
            "offset": offset, "limit": limit,
            "rows": [r.data for r in rows]}


# ── A 档：授权使用已登记源 ──────────────────────────────────────────────────
def authorize_source_use(owner_kind: str, owner_id: str, source: str,
                         authorized_sources) -> bool:
    """判断某 owner 能否使用某已登记源（A 档目录自助）。

    规则（fail-closed）：operator 与内部团队可用全部；wire/yizuo 只在显式授权
    清单里才有权；清单缺省（None）= 未授权。授权清单的来源（wire cell 授权 /
    facet 权限 / …）由各产品线适配器注入，本函数只做判定。
    """
    if owner_kind in ("operator", "internal"):
        return True
    if owner_kind in ("wire", "yizuo"):
        return bool(authorized_sources) and source in set(authorized_sources)
    return False


# ── C 档：发现工作台产出 → CrawlTask ─────────────────────────────────────────
def task_from_harness_export(manifest: dict, *, owner_kind: str, owner_id: str,
                             cadence=None) -> dict:
    """把 fd-scraw-harness 导出的 manifest 字典映射成 ``submit_crawl_task`` 的参数。

    只做结构性映射：``source_url`` → ``target_spec.url_template``；
    ``functions[].columns`` → ``extraction_spec``（字段名清单）。抽取细节仍由该
    manifest 语义决定，这里给的是可提交的最小形状（不新引擎）。
    """
    url = manifest.get("source_url") or manifest.get("url")
    if not url:
        raise ValueError("harness manifest has no source_url")
    extraction = []
    seen = set()
    for fn in manifest.get("functions", []) or []:
        for col in fn.get("columns", []) or []:
            name = col.get("name") if isinstance(col, dict) else None
            if name and name not in seen:
                seen.add(name)
                extraction.append({"name": name})
    return {
        "owner_kind": owner_kind, "owner_id": owner_id,
        "label": manifest.get("label") or manifest.get("name"),
        "target_spec": {"url_template": url, "via": "harness"},
        "extraction_spec": extraction or None,
        "cadence": cadence,
    }


# ── D 档：BYO 爬虫代码（仅内部/受信）────────────────────────────────────────
BYO_OWNER_KINDS = ("internal",)


def assert_byo_allowed(owner_kind: str) -> None:
    """BYO 代码提交只允许内部/受信 owner；外部用户只能提交声明式规格。"""
    if owner_kind not in BYO_OWNER_KINDS:
        raise PermissionError(
            f"BYO crawl code is internal-only; {owner_kind!r} may submit "
            f"declarative target/extraction specs only")


# ── B 档：执行一条用户定义的 CrawlTask（内核闭环）────────────────────────────
def run_crawl_task(session, task_id: int, *, client=None, proxy_client=None) -> dict:
    """执行一条 CrawlTask：安全闸 → 抓取抽取 → 投递 → 计量 → 落结局。

    A 档（``source`` 指向已登记源）由既有调度执行，不走本函数（返回
    ``{"status": "delegated_to_source_scheduler"}``）。B 档走 ``fetch_and_extract``。
    被安全闸拒过的任务（status=blocked）直接返回 blocked，不再发请求。
    """
    from fd_open_data_mcp.models import CrawlTask
    from fd_open_data_mcp.user_target import fetch_and_extract, validate_extraction_spec
    from fd_open_data_mcp.custody import finalize_delivery

    task = session.get(CrawlTask, task_id)
    if task is None:
        raise ValueError(f"crawl task {task_id} not found")
    if task.status == "blocked":
        return {"status": "blocked", "reason": task.reason}
    if task.source:
        return {"status": "delegated_to_source_scheduler", "source": task.source}
    # 存量行可能在本闸之前已准入：执行前再验一次，坏规格落 failed，不抛穿。
    try:
        validate_extraction_spec(task.extraction_spec)
    except ValueError as exc:
        task.status = "failed"
        task.outcome = "invalid_extraction"
        task.reason = f"extraction: {exc}"
        session.flush()
        return {"status": "failed", "reason": task.reason}

    task.status = "running"
    session.flush()
    try:
        res = fetch_and_extract(task.target_spec, task.extraction_spec,
                                client=client, proxy_client=proxy_client,
                                owner_kind=task.owner_kind, owner_id=task.owner_id)
    except Exception as exc:  # noqa: BLE001 — 传输/解析异常必须落终态，不能悬在 running
        task.status = "failed"
        task.outcome = "fetch_failed"
        task.reason = f"exception: {exc}"
        session.flush()
        return {"status": "failed", "reason": task.reason}
    if not res["ok"]:
        task.status = "failed"
        task.outcome = "fetch_failed"
        task.reason = res["reason"]
        session.flush()
        return {"status": "failed", "reason": res["reason"]}
    delivery = finalize_delivery(session, task.id, res["rows"])
    out = {"status": "delivered", **delivery}
    if res.get("pages") is not None:
        out["pages"] = res["pages"]
    if res.get("partial_reason"):
        task.outcome = "partial"
        task.reason = f"partial: {res['partial_reason']}"
        session.flush()
        out["outcome"] = "partial"
        out["partial_reason"] = res["partial_reason"]
    return out
