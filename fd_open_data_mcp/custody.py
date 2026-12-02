"""Custody adapters for self-serve crawl intake (crawl-intake).

内核只有一份；三类 owner 只在「归属/落点/付费」三件事上分叉，这三件事就是
``CustodyProfile``。本模块是那条分叉线：``resolve_custody`` 把 (owner_kind,
owner_id) 解析成 profile，``adapter_for`` 返回该 owner 的适配器，适配器实现三个
接点 ``deliver / record_usage``（``resolve`` 由本模块统一处理）。

本期只实现 internal 适配器；wire / yizuo 适配器留显式 pending 桩（各自的落点
接线在后续任务里补），但契约先定完整，避免以后各写各的。

粤ponytail: 这是新逻辑的第一块，带自检测试 ``tests/test_custody.py``。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

VALID_OWNER_KINDS = ("wire", "yizuo", "internal")

#: B-tier (user-defined target) capability switch, dark by default. Same
#: comma-list grammar as ``federation.federated_read_enabled``: blank/0/off =
#: off; 1/true/on/all = every owner; otherwise tokens of ``owner_kind`` (whole
#: product line) or ``owner_kind:owner_id`` (a single owner) are admitted.
B_TIER_FLAG_ENV = "FD_MCP_B_TIER_ENABLED"


def b_tier_enabled(owner_kind: str, owner_id: str, raw: str | None = None) -> bool:
    """Whether B-tier intake is open for (owner_kind, owner_id)."""
    value = (raw if raw is not None else os.environ.get(B_TIER_FLAG_ENV, "")).strip().lower()
    if not value or value in ("0", "false", "off", "no"):
        return False
    if value in ("1", "true", "on", "yes", "all"):
        return True
    kind = owner_kind.strip().lower()
    owner = owner_id.strip().lower()
    return any(tok == kind or tok == f"{kind}:{owner}"
               for tok in (p.strip() for p in value.split(",")) if tok)


@dataclass(frozen=True)
class CustodyProfile:
    """一个 CrawlTask 的「归属 / 落点 / 付费」三元组。"""
    owner_kind: str
    owner_id: str
    destination: str   # 'cell:<ref>' / 'sandbox:<sub>' / 'team:<id>'
    payer: str         # 'wire' / 'wanxing' / 'none'


def resolve_custody(owner_kind: str, owner_id: str) -> CustodyProfile:
    """把 owner 解析成 CustodyProfile。未知 owner_kind 直接拒绝。"""
    if not owner_id:
        raise ValueError("owner_id is required")
    if owner_kind == "wire":
        return CustodyProfile(owner_kind, owner_id, f"cell:{owner_id}", "wire")
    if owner_kind == "yizuo":
        return CustodyProfile(owner_kind, owner_id, f"sandbox:{owner_id}", "wanxing")
    if owner_kind == "internal":
        return CustodyProfile(owner_kind, owner_id, f"team:{owner_id}", "none")
    raise ValueError(f"unknown owner_kind: {owner_kind!r}")


class CustodyAdapter:
    """接点契约：交付产出 + 记一条用量。子类实现，内核只调这两个。"""
    owner_kind = ""

    def deliver(self, profile: CustodyProfile, task_id: int,
                rows: Iterable[dict]) -> dict:
        raise NotImplementedError

    def record_usage(self, profile: CustodyProfile, usage: dict) -> dict:
        raise NotImplementedError


class _FileStoreAdapter(CustodyAdapter):
    """落点写入型适配器的公共骨架：按 owner 分目录写 JSONL。

    真实落点（cell 数据根 / 用户沙箱根）由环境变量指定；适配器只认「根目录 +
    owner 子目录」，于是接线到真实存储只是替换 root，不改适配器逻辑。
    """
    root_env = ""
    subdir_prefix = ""

    def _root(self) -> Path:
        return Path(os.environ.get(self.root_env,
                                   str(Path.cwd() / self.subdir_prefix)))

    def deliver(self, profile: CustodyProfile, task_id: int, rows: Iterable[dict]) -> dict:
        dest = self._root() / profile.owner_id.replace("/", "_")
        dest.mkdir(parents=True, exist_ok=True)
        path = dest / f"task-{task_id}.jsonl"
        n = 0
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                n += 1
        return {"destination": profile.destination, "path": str(path), "rows_written": n}


class WireAdapter(_FileStoreAdapter):
    """wire 企业客户：落该 cell 数据根（FD_CELL_DATA_ROOT 指向 cell 卷）。"""
    owner_kind = "wire"
    root_env = "FD_CELL_DATA_ROOT"
    subdir_prefix = "cell-store"

    def deliver(self, profile, task_id, rows):
        # destination 形如 'cell:<ref>'，用 ref 作为 cell 子目录
        ref = profile.destination.split(":", 1)[-1]
        dest = self._root() / ref.replace("/", "_")
        dest.mkdir(parents=True, exist_ok=True)
        path = dest / f"task-{task_id}.jsonl"
        n = 0
        with path.open("w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
                n += 1
        return {"destination": profile.destination, "path": str(path), "rows_written": n}

    def record_usage(self, profile, usage):
        # wire 行数额度轨：事件带 payer=wire，供 wire 记账翻译；本层不写 wire 账本。
        return {"payer": profile.payer, **usage}


class YizuoAdapter(_FileStoreAdapter):
    """壹座/facet 终端用户：落该用户沙箱数据域（FD_SANDBOX_ROOT）。"""
    owner_kind = "yizuo"
    root_env = "FD_SANDBOX_ROOT"
    subdir_prefix = "sandbox-store"

    def record_usage(self, profile, usage):
        return {"payer": profile.payer, **usage}


class InternalAdapter(_FileStoreAdapter):
    """内部团队：落团队 store（JSONL），免费，不写任何外部账本。"""
    owner_kind = "internal"
    root_env = "FD_TEAM_STORE_DIR"
    subdir_prefix = "team-store"

    def record_usage(self, profile: CustodyProfile, usage: dict) -> dict:
        # 免费轨：只回事件，不投外部账本。
        return {"payer": profile.payer, **usage}


_ADAPTERS = {
    "internal": InternalAdapter(),
    "wire": WireAdapter(),
    "yizuo": YizuoAdapter(),
}


def adapter_for(owner_kind: str) -> CustodyAdapter:
    try:
        return _ADAPTERS[owner_kind]
    except KeyError:
        raise ValueError(f"unknown owner_kind: {owner_kind!r}")


def submit_task(session, *, owner_kind: str, owner_id: str,
                target_spec: dict, extraction_spec=None, cadence=None,
                source=None, label=None):
    """intake 接缝：解析 custody → 过目标安全闸 → 落一条 CrawlTask 行并返回。

    A 档（``source`` 指向已登记源）跳过目标闸；B 档（``target_spec`` 带 URL）在
    登记时即过闸——被拒目标落 ``status='blocked'``，不产生任何运行请求，闭环
    「被拒目标零请求」。安全闸只判定 + 给出待连接 IP；真正「锁 IP 连接」在 fetch
    层接线。调用方持有 session 事务。
    """
    from fd_open_data_mcp.models import CrawlTask
    from fd_open_data_mcp.target_safety import check_url_static

    profile = resolve_custody(owner_kind, owner_id)

    # B 档 = 用户定义目标（无登记源）。能力开关关闭时停「新」提交；已准入的存量
    # 行不查开关、不删不改（回滚保留数据）。A 档（有 source）不受影响。
    if source is None and not b_tier_enabled(owner_kind, owner_id):
        raise PermissionError(
            "b-tier:disabled: user-defined target crawl intake is not enabled "
            f"for {owner_kind}/{owner_id}")

    status, reason, verdict = "submitted", None, None
    url = (target_spec or {}).get("url_template")
    if source is None and url:
        # 登记时只做 scheme + 字面 IP 判定；域名解析与「锁 IP 连接」在执行前
        # 的 check_target 执行（避免登记期解析的 TOCTOU，也保持流水线快）。
        verdict = check_url_static(url)
        if not verdict["ok"]:
            status, reason = "blocked", verdict["reason"]

    # B 档没有 manifest 兜底抽取，规格必须在准入时就结构可用——否则执行到
    # fetch 才抛 ValueError，任务永远不会被标结局（crawl-intake D3）。
    if source is None and status == "submitted":
        from fd_open_data_mcp.user_target import validate_extraction_spec
        try:
            validate_extraction_spec(extraction_spec)
        except ValueError as exc:
            status, reason = "blocked", f"extraction: {exc}"

    task = CrawlTask(
        owner_kind=owner_kind, owner_id=owner_id, label=label,
        source=source, target_spec=target_spec,
        extraction_spec=extraction_spec, cadence=cadence,
        destination=profile.destination, payer=profile.payer,
        status=status, reason=reason, safety_verdict=verdict,
    )
    session.add(task)
    session.flush()
    return task, profile


def build_usage_event(*, owner_kind: str, owner_id: str, task_id: int,
                      rows: int, bytes_written: int, duration_ms: int,
                      outcome: str) -> dict:
    """一次抓取产出一条统一 usage 事件（crawl-usage）；各适配器翻译成各自账本。"""
    return {
        "owner_kind": owner_kind, "owner_id": owner_id, "task_id": task_id,
        "rows": rows, "bytes": bytes_written, "duration_ms": duration_ms,
        "outcome": outcome,
    }


def finalize_delivery(session, task_id: int, rows: Iterable[dict], *,
                      bytes_written: int = 0, duration_ms: int = 0,
                      outcome: str = "ok") -> dict:
    """抓取完成后收口：投递到 owner custody、记 usage、落任务结局。

    投递失败 SHALL 把任务标 failed 并保留原因，不静默吞掉。返回
    ``{"task_id", "status", "delivery", "usage"}``。
    """
    from fd_open_data_mcp.models import CrawlTask

    task = session.get(CrawlTask, task_id)
    if task is None:
        raise ValueError(f"crawl task {task_id} not found")
    profile = resolve_custody(task.owner_kind, task.owner_id)
    adapter = adapter_for(task.owner_kind)
    rows = list(rows)

    task.status = "running"
    session.flush()
    try:
        delivery = adapter.deliver(profile, task.id, rows)
        usage = adapter.record_usage(profile, build_usage_event(
            owner_kind=task.owner_kind, owner_id=task.owner_id, task_id=task.id,
            rows=len(rows), bytes_written=bytes_written,
            duration_ms=duration_ms, outcome=outcome))
    except Exception as exc:  # noqa: BLE001 — 交付失败必须落结局，不中断调用方
        task.status = "failed"
        task.outcome = "delivery_failed"
        task.reason = f"delivery failed: {exc}"
        session.flush()
        raise
    # Durable, callable home: persist rows so `crawl_result` can serve them back
    # (custody adapters may write to ephemeral files; this table survives restarts).
    from fd_open_data_mcp.models import CrawlResultRow
    session.query(CrawlResultRow).filter(CrawlResultRow.task_id == task.id).delete()
    for i, row in enumerate(rows):
        session.add(CrawlResultRow(task_id=task.id, seq=i, data=row))
    task.status = "delivered"
    task.outcome = outcome
    task.reason = None
    session.flush()
    return {"task_id": task.id, "status": task.status,
            "delivery": delivery, "usage": usage}
