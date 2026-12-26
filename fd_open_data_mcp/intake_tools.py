"""Self-serve crawl-intake MCP tools (self-serve-crawl-intake, pack-facing).

用户面（commercial 工具，pack 的 allowTools 只能取 commercial 集）：

- ``crawl_request``  — 提交一条 CrawlTask（owner 作用域 + 目标安全闸 + 落自己 custody）
- ``crawl_tasks``    — 列出自己名下的任务
- ``crawl_task``     — 查自己某条任务

安全边界（为什么申请面可以 commercial）：这些工具只写一条归属该 owner 的
``crawl_tasks`` 行，落点由 CustodyProfile 决定、结构性不可能写 canonical 或他人
store；被安全闸拒绝的目标落 blocked、零请求。**执行**（真正发请求抓取）不在此面，
由平台侧的 internal 运行面（dispatcher/runner）消费 crawl_tasks 完成——控制面不
在执行关键路径。

身份：owner 由部署配置（FD_INTAKE_OWNER_IDS 允许集 / 或单个 FD_INTAKE_OWNER_KIND+ID）
决定；工具参数必须在允许集内，否则拒绝（共享 bearer 不承载客户身份，不能让调用方自报 owner）。
"""
from __future__ import annotations

import logging

from fastmcp import FastMCP

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.intake import (
    submit_crawl_task, list_crawl_tasks, get_crawl_task, read_crawl_result,
    resolve_intake_owner, OwnerIdentityError,
)

logger = logging.getLogger(__name__)


def register_crawl_intake_tools(mcp: FastMCP) -> None:
    def _session():
        return get_database().get_session()

    def _forbidden(owner_kind: str, owner_id: str) -> dict | None:
        try:
            resolve_intake_owner(owner_kind, owner_id)
        except OwnerIdentityError as exc:
            return {"error": "forbidden", "detail": str(exc)}
        return None

    @mcp.tool(annotations=annotations_for("crawl_request"))
    def crawl_request(
        owner_kind: str,
        owner_id: str,
        target_url: str | None = None,
        fields: list[dict] | None = None,
        source: str | None = None,
        cadence: str | None = None,
        label: str | None = None,
    ) -> dict:
        """提交一条自助抓取任务（CrawlTask）。

        ``owner_kind`` ∈ wire / yizuo / internal；``owner_id`` 是该 owner 的身份
        （wire=customer_ref、yizuo=用户 sub、internal=团队）。二选一：
        - 抓一个陌生目标：给 ``target_url`` + ``fields``（[{name, selector, attr?}]）
        - 用目录里已有源：给 ``source``（源名）
        返回任务快照；被目标安全闸拒绝时 status='blocked' 并带 reason，不产生任何请求。
        """
        denied = _forbidden(owner_kind, owner_id)
        if denied:
            return denied
        s = _session()
        try:
            snap = submit_crawl_task(
                s, owner_kind=owner_kind, owner_id=owner_id,
                target_spec={"url_template": target_url} if target_url else {},
                extraction_spec=fields, cadence=cadence, source=source,
                label=label)
            s.commit()
            return snap
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("crawl_tasks"))
    def crawl_tasks(owner_kind: str, owner_id: str,
                    limit: int = 50) -> list[dict] | dict:
        """列出该 owner 名下的抓取任务（按创建时间倒序）。"""
        denied = _forbidden(owner_kind, owner_id)
        if denied:
            return denied
        s = _session()
        try:
            return list_crawl_tasks(s, owner_kind=owner_kind, owner_id=owner_id,
                                    limit=limit)
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("crawl_task"))
    def crawl_task(owner_kind: str, owner_id: str, task_id: int) -> dict:
        """查该 owner 名下某条任务的详情；不属于该 owner 返回 not_found。"""
        denied = _forbidden(owner_kind, owner_id)
        if denied:
            return denied
        s = _session()
        try:
            row = get_crawl_task(s, owner_kind=owner_kind, owner_id=owner_id,
                                 task_id=task_id)
            return row or {"status": "not_found"}
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("crawl_result"))
    def crawl_result(owner_kind: str, owner_id: str, task_id: int,
                     limit: int = 100, offset: int = 0) -> dict:
        """读取该 owner 某条任务抓到的数据（owner 作用域、分页，最多 1000/页）。

        这是抓取产出的调用面：交付时行已持久化，重启不失。只返回该 owner
        自己的任务；他人任务返回 not_found。
        """
        denied = _forbidden(owner_kind, owner_id)
        if denied:
            return denied
        s = _session()
        try:
            return read_crawl_result(s, owner_kind=owner_kind, owner_id=owner_id,
                                     task_id=task_id, limit=limit, offset=offset)
        finally:
            s.close()

    @mcp.tool(annotations=annotations_for("crawl_run_task"))
    def crawl_run_task(owner_kind: str, owner_id: str, task_id: int) -> dict:
        """在本节点立即执行该 owner 名下的某条抓取任务（确定性执行，不开 LLM 会话）。

        这是本地节点的「谁真正去抓」落点：facet work 的 tool executor
        （kernel ``createToolExecutor`` → ``POST /local/rpc`` 的 JSON-RPC
        ``tools/call``）按 run-card 的 ``input.arguments`` 调本工具，也可以直接
        调来「立即跑一次」。执行走 ``intake.run_crawl_task``（安全闸 → 抓取抽取
        → 投递 → 计量 → 落结局），写本地账本 ``~/.finddata/node/runs.jsonl`` 并
        发 ``crawl.run`` 事件；成功的 ``status`` 是 ``delivered``。
        owner 作用域：属于别人的任务返回 ``{"status": "not_found"}``，
        不在部署允许集的 owner 返回 ``forbidden``。
        """
        denied = _forbidden(owner_kind, owner_id)
        if denied:
            return denied
        from fd_open_data_mcp.localnode import runner as local_runner
        from fd_open_data_mcp.models import CrawlTask

        s = _session()
        try:
            row = s.get(CrawlTask, task_id)
            if row is None or row.owner_kind != owner_kind or row.owner_id != owner_id:
                return {"status": "not_found", "task_id": task_id}
            return local_runner.run_task_local(s, row)
        finally:
            s.close()
