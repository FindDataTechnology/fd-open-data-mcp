"""Data-flow steward + notify MCP tools (data-flow-steward-pack, pack-facing).

Commercial user surface:
- data_flow_create / data_flow_update / data_flow_list / data_flow_get — manage
  the caller's long-lived monitored flow (owner-scoped).
- notify — deliver a message to the caller's declared channels (IM/webhook/email).

Safety: all writes are owner-scoped (cross-owner refused); notify only sends to
channels the caller declares for their own owner. Actual per-cadence execution
is the platform scheduler (internal), not these tools.
"""
from __future__ import annotations

import logging

from fastmcp import FastMCP

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.dataflow import (
    create_data_flow, update_data_flow, list_data_flows, get_data_flow,
    list_data_flow_deliveries,
)
from fd_open_data_mcp.notify import notify as _notify

logger = logging.getLogger(__name__)


def register_dataflow_tools(mcp: FastMCP) -> None:
    def _session():
        return get_database().get_session()

    @mcp.tool(annotations=annotations_for("data_flow_create"))
    def data_flow_create(owner_kind: str, owner_id: str, target: dict,
                         source_kind: str = "existing", source_ref: str | None = None,
                         cadence: str | None = None,
                         delivery_targets: list[dict] | None = None,
                         dashboard_ref: str | None = None,
                         label: str | None = None) -> dict:
        """创建一条长期维护的数据流（owner 作用域）。

        ``target`` 形如 {"ref": "<概念/指标>"}；``source_kind`` ∈ existing|crawl，
        crawl 时 ``source_ref`` 填绑定的 crawl_task id；``delivery_targets`` 形如
        [{channel: im|webhook|email, ...}]。返回数据流快照。
        """
        s = _session()
        try:
            f = create_data_flow(s, owner_kind=owner_kind, owner_id=owner_id,
                                 target=target, source_kind=source_kind,
                                 source_ref=source_ref, cadence=cadence,
                                 delivery_targets=delivery_targets,
                                 dashboard_ref=dashboard_ref, label=label)
            s.commit()
            return f.toDict()
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("data_flow_update"))
    def data_flow_update(owner_kind: str, owner_id: str, flow_id: int,
                         cadence: str | None = None,
                         delivery_targets: list[dict] | None = None,
                         dashboard_ref: str | None = None,
                         target: dict | None = None,
                         source_kind: str | None = None,
                         source_ref: str | None = None,
                         status: str | None = None,
                         label: str | None = None) -> dict:
        """调整已有数据流（节奏/投递/看板/目标/状态）。仅能改自己的流。"""
        s = _session()
        try:
            f = update_data_flow(s, owner_kind=owner_kind, owner_id=owner_id,
                                 flow_id=flow_id, cadence=cadence,
                                 delivery_targets=delivery_targets,
                                 dashboard_ref=dashboard_ref, target=target,
                                 source_kind=source_kind, source_ref=source_ref,
                                 status=status, label=label)
            if f is None:
                return {"status": "not_found"}
            s.commit()
            return f.toDict()
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("data_flow_list"))
    def data_flow_list(owner_kind: str, owner_id: str, limit: int = 50) -> list[dict]:
        """列出该 owner 的数据流（含最近结局）。"""
        s = _session()
        try:
            return list_data_flows(s, owner_kind=owner_kind, owner_id=owner_id,
                                   limit=limit)
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("data_flow_get"))
    def data_flow_get(owner_kind: str, owner_id: str, flow_id: int) -> dict:
        """查该 owner 某条数据流详情；不属于该 owner 返回 not_found。"""
        s = _session()
        try:
            row = get_data_flow(s, owner_kind=owner_kind, owner_id=owner_id,
                                flow_id=flow_id)
            return row or {"status": "not_found"}
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("data_flow_deliveries"))
    def data_flow_deliveries(owner_kind: str, owner_id: str, flow_id: int,
                             limit: int = 50, offset: int = 0) -> dict:
        """查该 owner 某条数据流的逐条投递历史（发起者/通道/目标/结局/时间，新到旧）。

        每行含 ``initiator``（触发该轮的主体，如 ``scheduler``）、``owner_*``、
        ``channel``、``target``、``status``、``error``。只返回自己的流；不属于该
        owner 返回 `{"status": "not_found"}`。``limit`` 上限 200，``offset`` 翻页。
        """
        s = _session()
        try:
            rows = list_data_flow_deliveries(
                s, owner_kind=owner_kind, owner_id=owner_id, flow_id=flow_id,
                limit=limit, offset=offset)
            if rows is None:
                return {"status": "not_found"}
            return {"flow_id": flow_id, "deliveries": rows, "count": len(rows)}
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("notify"))
    def notify(owner_kind: str, owner_id: str, message: str,
               channels: list[dict] | None = None, subject: str | None = None) -> dict:
        """把一条消息投递到声明通道；未给通道时按 owner 解析其绑定的 IM 通道。

        逐条记结局（sent/failed/skipped）；未绑定的 owner 记 `skipped:not_bound`
        （绝不误发）。未配置的通道如实报 skipped，不冒充已发送。
        """
        return _notify(message=message, channels=channels or [], subject=subject,
                       owner_kind=owner_kind, owner_id=owner_id)
