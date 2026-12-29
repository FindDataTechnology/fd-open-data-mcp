"""自助爬虫的两件 MCP 工具（ai-native-substrate W3）：``source_probe`` + ``source_request``。

商业面（commercial 集，pack 可引用；scope ``data:crawl:request``）：

- ``source_probe``   — 给一个 URL：过安全闸 → 抓一页 → 结构证据（title/表格/字段候选）
  + ``suggested_extraction_spec``；每次调用写 probe 台账（被拒也记）。
- ``source_request`` — 给一个 URL（字段可省略，自动用 probe 的建议字段）→ 落一条
  ``CrawlTask``；之后由本地节点（``python -m fd_open_data_mcp.localnode run-due`` 或
  facet work 的 tool executor）按排期确定性执行。

与 ``crawl_request`` 同一条安全边界：owner 必须在部署允许集内（fail-closed），
被安全闸拒的目标落 blocked 且零请求，写只落调用者自己的 custody。
"""
from __future__ import annotations

import logging

from fastmcp import FastMCP

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.intake import (
    OwnerIdentityError,
    resolve_intake_owner,
    submit_crawl_task,
)
from fd_open_data_mcp.localnode.schedule import normalize_cadence, schedule_view
from fd_open_data_mcp.source_probe import probe_source
from fd_open_data_mcp.user_target import validate_extraction_spec

logger = logging.getLogger(__name__)


def _probe_summary(probe: dict) -> dict:
    """给 MCP 返回的 probe 摘要：证据全给、候选只留前 5。"""
    return {
        "ok": probe.get("ok"),
        "stage": probe.get("stage"),
        "reason": probe.get("reason"),
        "url": probe.get("url"),
        "final_url": probe.get("final_url"),
        "status_code": probe.get("status_code"),
        "title": probe.get("title"),
        "tables": probe.get("tables") or [],
        "field_candidates": (probe.get("field_candidates") or [])[:5],
        "suggested_extraction_spec": probe.get("suggested_extraction_spec") or [],
        "suggested_collection": probe.get("suggested_collection"),
        "suggested_item_selector": probe.get("suggested_item_selector"),
        "suggested_fields": probe.get("suggested_fields"),
        "suggested_pagination": probe.get("suggested_pagination"),
        "preview_rows": (probe.get("preview_rows") or [])[:3],
        "needs_fields": probe.get("needs_fields"),
        "json_script_selector": probe.get("json_script_selector"),
    }


def register_source_tools(mcp: FastMCP) -> None:
    def _session():
        return get_database().get_session()

    def _check_owner(owner_kind: str, owner_id: str) -> dict | None:
        try:
            resolve_intake_owner(owner_kind, owner_id)
        except OwnerIdentityError as exc:
            return {"error": "forbidden", "detail": str(exc)}
        return None

    @mcp.tool(annotations=annotations_for("source_probe"))
    def source_probe(url: str, respect_robots: bool = True,
                     owner_kind: str | None = None, owner_id: str | None = None) -> dict:
        """侦查一个候选数据源（不落任务）：返回页面结构证据与建议抽取字段。

        流程：安全闸（字面 IP / DNS / 重定向逐跳）→ robots.txt → 抓一页 →
        抽 title、表格（列头+样例行）、重复元素字段候选 → 给出可直接喂给
        ``crawl_request`` / ``source_request`` 的 suggested_extraction_spec。
        被安全闸拒绝时 ok=False 且零内容返回（requests_sent 可能为 0）。
        每次调用写一行 probe 台账。
        """
        owner = None
        if owner_kind and owner_id:
            denied = _check_owner(owner_kind, owner_id)
            if denied:
                return denied
            owner = {"owner_kind": owner_kind, "owner_id": owner_id}
        return probe_source(url, respect_robots=respect_robots, owner=owner)

    @mcp.tool(annotations=annotations_for("source_request"))
    def source_request(owner_kind: str, owner_id: str, url: str,
                       fields: list[dict] | None = None,
                       cadence: str | None = None,
                       label: str | None = None,
                       respect_robots: bool = True) -> dict:
        """从「一个 URL」直接建一条自助采集任务（周期用 UTC cron 或 hourly/daily/weekly）。

        1) 先 probe 该 URL（安全闸 → 抓一页 → 结构证据）；
        2) ``fields`` 省略时用 probe 的 suggested_extraction_spec（没有结构就返回
           status='needs_fields'，不硬造规则）；
        3) 落一条 CrawlTask（owner 作用域、过目标安全闸），``schedule`` 字段给的是
           人话排期（UTC + 本地），不是裸 cron；
        4) 之后由本地节点 run-due（或 facet work tool executor）按排期执行。
        """
        denied = _check_owner(owner_kind, owner_id)
        if denied:
            return denied
        try:
            normalized_cadence = normalize_cadence(cadence)
        except ValueError as exc:
            return {"status": "rejected", "reason": f"invalid_cadence: {exc}"}

        probe = probe_source(url, respect_robots=respect_robots,
                             owner={"owner_kind": owner_kind, "owner_id": owner_id})
        summary = _probe_summary(probe)
        if not probe.get("ok"):
            return {"status": "probe_failed", "reason": probe.get("reason"),
                    "stage": probe.get("stage"), "probe": summary}

        spec = fields if fields else probe.get("suggested_extraction_spec")
        if not spec:
            return {"status": "needs_fields",
                    "reason": "page has no distinguishable field structure; pass fields explicitly",
                    "probe": summary}
        try:
            validate_extraction_spec(spec)
        except ValueError as exc:
            return {"status": "rejected", "reason": f"extraction: {exc}", "probe": summary}

        s = _session()
        try:
            snap = submit_crawl_task(
                s, owner_kind=owner_kind, owner_id=owner_id,
                target_spec={"url_template": probe.get("final_url") or url},
                extraction_spec=spec, cadence=normalized_cadence,
                label=label or probe.get("title"))
            s.commit()
        finally:
            s.close()
        return {
            "status": snap.get("status"),
            "task": snap,
            "schedule": schedule_view(normalized_cadence),
            "probe": summary,
        }