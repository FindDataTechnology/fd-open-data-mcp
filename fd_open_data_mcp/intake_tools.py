"""Built-in cloud crawl request tools (self-serve-crawl-intake, consumer-facing).

用户面（commercial 工具，pack 的 allowTools 只能取 commercial 集）：

- ``crawl_request``        — 提交一条云平台采集/爬虫部署申请；给 URL 时自动
  probe 并生成抽取字段建议，不需要用户自己写爬虫；也支持直接指定已有源。
- ``crawl_request_status`` — 查看自己名下的申请/任务进度，读取交付结果。

安全边界：这些工具只写一条归属该 owner 的 ``crawl_tasks`` 行，落点由
CustodyProfile 决定、结构性不可能写 canonical 或他人 store；被安全闸拒绝的
目标落 blocked、零请求。**执行**由平台侧运行面消费 crawl_tasks 完成。

身份：已登录调用带 delegation grant 时，``grant.sub`` 就是 owner（默认
owner_kind=wire），不需要用户自报身份；兼容旧调用时仍接受显式
owner_kind/owner_id 并校验部署允许集（FD_INTAKE_OWNER_IDS / 单 owner 配置）。
其余旧工具（crawl_tasks / crawl_task / crawl_result / crawl_run_task）仍保留
为内部兼容实现，但不再出现在默认消费者 tools/list。
"""
from __future__ import annotations

import logging
import os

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

    def _caller_owner(owner_kind: str | None,
                      owner_id: str | None) -> tuple[tuple[str, str] | None, dict | None]:
        """Resolve the request owner: verified grant identity first, allow-list fallback."""
        if bool(owner_kind) != bool(owner_id):
            return None, {
                "error": "forbidden",
                "detail": "provide both owner_kind and owner_id, or omit both to use the authenticated identity",
            }
        from fd_open_data_mcp.authz import current_request_grant
        grant = current_request_grant()
        if grant is not None and grant.mode == "grant" and getattr(grant, "sub", None):
            kind = os.environ.get("FD_INTAKE_GRANT_OWNER_KIND", "wire").strip() or "wire"
            grant_owner = (kind, str(grant.sub))
            # Login identity is authoritative: explicit owner params may only
            # restate the grant identity, never pick someone else's custody.
            # This path does not require a deployment allow-list — any signed-in
            # user can apply for their own crawl.
            if owner_kind or owner_id:
                if (owner_kind, owner_id) != grant_owner:
                    return None, {
                        "error": "forbidden",
                        "detail": "owner_kind/owner_id must match the authenticated delegation grant",
                    }
            return grant_owner, None
        # Legacy shared-bearer path: deployment pins the allowed owners (fail-closed).
        if owner_kind and owner_id:
            denied = _forbidden(owner_kind, owner_id)
            if denied:
                return None, denied
            return (owner_kind, owner_id), None
        try:
            from fd_open_data_mcp.intake import _configured_owners
            allowed = _configured_owners()
        except Exception as exc:  # noqa: BLE001
            return None, {"error": "forbidden", "detail": str(exc)}
        if len(allowed) == 1:
            return next(iter(allowed)), None
        return None, {
            "error": "identity_required",
            "detail": "call with a verified delegation grant (login), or pass owner_kind/owner_id from the deployment allow-list",
        }

    @mcp.tool(annotations=annotations_for("crawl_request"))
    def crawl_request(
        owner_kind: str | None = None,
        owner_id: str | None = None,
        target_url: str | None = None,
        source: str | None = None,
        fields: list[dict] | None = None,
        cadence: str | None = None,
        label: str | None = None,
        respect_robots: bool = True,
        dry_run: bool = False,
        item_selector: str | None = None,
        max_rows: int = 200,
        next_selector: str | None = None,
        max_pages: int = 5,
    ) -> dict:
        """申请云平台部署数据抓取（内置用户能力，不需要用户自己写爬虫）。

        典型只用两步：
        1) ``crawl_request(target_url="https://example.com/list", cadence="daily")``
           —— 平台自动 probe 页面、识别表格/重复卡片列表并推断抽取字段，创建
           申请；页面没有可识别结构时返回 status='needs_fields' 并给出 probe 证据；
        2) ``crawl_request_status(task_id=...)`` 查看进度与交付结果。

        列表/表格页面会自动按行抽取（多行结果）；也可显式传 ``item_selector``
        （重复条目容器，如 ``div.card`` / ``table.quotes tr``）与 ``fields``
        （[{name, selector, attr?}]；在容器内查找；表格列也可用 col，自身文本用
        self）；``max_rows`` 控制最多返回多少行（默认 200，最大 1000）。
        页面有「下一页」链接（rel=next / next 类 / 分页容器「下一页」）时 probe
        自动给出 ``suggested_pagination.next_selector``，默认最多翻 5 页并合并行
        （``max_pages`` 可设 1..20；也可显式传 ``next_selector``）。
        也可用 ``source`` 选择目录里已有源。``dry_run=True`` 只 probe 并返回
        前 3 行 preview_rows，不建任务。登录用户（带 delegation grant）自动以
        grant.sub 作为 owner；未登录/共享 bearer 需显式传 owner（并在部署允许集内）。
        被目标安全闸拒绝时 status='blocked' 且零请求。
        """
        owner, denied = _caller_owner(owner_kind, owner_id)
        if denied:
            return denied
        if not target_url and not source:
            return {"error": "target_required",
                    "detail": "provide target_url (cloud crawl a new page) or source (existing catalog source)"}
        try:
            from fd_open_data_mcp.localnode.schedule import normalize_cadence, schedule_view
            from fd_open_data_mcp.source_probe import probe_source
            from fd_open_data_mcp.source_tools import _probe_summary
            from fd_open_data_mcp.user_target import (
                validate_extraction_spec, validate_item_selector,
                validate_next_selector,
            )
        except Exception as exc:  # noqa: BLE001
            return {"error": "crawl_runtime_unavailable", "detail": str(exc)}
        normalized_cadence = None
        if cadence:
            try:
                normalized_cadence = normalize_cadence(cadence)
            except ValueError as exc:
                return {"status": "rejected", "reason": f"invalid_cadence: {exc}"}
        try:
            eff_max_rows = max(1, min(int(max_rows), 1000))
        except (TypeError, ValueError):
            return {"status": "rejected", "reason": "max_rows must be an integer between 1 and 1000"}
        try:
            eff_max_pages = max(1, min(int(max_pages), 20))
        except (TypeError, ValueError):
            return {"status": "rejected", "reason": "max_pages must be an integer between 1 and 20"}
        if item_selector is not None:
            item_selector = item_selector.strip() or None
            if item_selector:
                try:
                    validate_item_selector(item_selector)
                except ValueError as exc:
                    return {"status": "rejected", "reason": f"item_selector: {exc}"}
        if next_selector is not None:
            next_selector = next_selector.strip() or None
            if next_selector:
                try:
                    validate_next_selector(next_selector)
                except ValueError as exc:
                    return {"status": "rejected", "reason": f"next_selector: {exc}"}
        probe_summary = None
        spec = fields
        final_url = target_url
        effective_item_selector = item_selector
        effective_next_selector = next_selector
        effective_json_script_selector = None
        if target_url and (fields is None or dry_run):
            probe = probe_source(
                target_url, respect_robots=respect_robots,
                owner={"owner_kind": owner[0], "owner_id": owner[1]},
            )
            probe_summary = _probe_summary(probe)
            if dry_run:
                if not probe.get("ok"):
                    return {"status": "probe_failed", "reason": probe.get("reason"),
                            "stage": probe.get("stage"), "probe": probe_summary,
                            "schedule": schedule_view(normalized_cadence) if normalized_cadence else None}
                return {"status": "probe_only", "probe": probe_summary,
                        "schedule": schedule_view(normalized_cadence) if normalized_cadence else None}
            if not probe.get("ok"):
                return {"status": "probe_failed", "reason": probe.get("reason"),
                        "stage": probe.get("stage"), "probe": probe_summary}
            final_url = probe.get("final_url") or target_url
            collection = probe.get("suggested_collection") or {}
            effective_json_script_selector = (
                collection.get("json_script_selector")
                or probe.get("json_script_selector"))
            if fields is not None:
                spec = fields
            elif collection:
                spec = collection.get("fields")
                if not effective_item_selector:
                    effective_item_selector = collection.get("item_selector")
                if not effective_next_selector:
                    pagination = probe.get("suggested_pagination") or {}
                    effective_next_selector = pagination.get("next_selector")
            else:
                spec = probe.get("suggested_extraction_spec")
            if not spec:
                return {"status": "needs_fields",
                        "reason": "page has no distinguishable field structure; pass fields explicitly",
                        "probe": probe_summary}
        if spec:
            try:
                validate_extraction_spec(spec)
            except ValueError as exc:
                return {"status": "rejected", "reason": f"extraction: {exc}", "probe": probe_summary}
        if effective_item_selector:
            try:
                validate_item_selector(effective_item_selector)
            except ValueError as exc:
                return {"status": "rejected", "reason": f"item_selector: {exc}", "probe": probe_summary}
        if effective_next_selector:
            try:
                validate_next_selector(effective_next_selector)
            except ValueError as exc:
                return {"status": "rejected", "reason": f"next_selector: {exc}", "probe": probe_summary}
        target_spec = {"url_template": final_url} if final_url else {}
        if effective_item_selector:
            target_spec["item_selector"] = effective_item_selector
        if eff_max_rows != 200:
            target_spec["max_rows"] = eff_max_rows
        if effective_next_selector:
            target_spec["next_selector"] = effective_next_selector
            target_spec["max_pages"] = eff_max_pages
        if effective_json_script_selector:
            target_spec["json_script_selector"] = effective_json_script_selector
        s = _session()
        try:
            try:
                snap = submit_crawl_task(
                    s, owner_kind=owner[0], owner_id=owner[1],
                    target_spec=target_spec,
                    extraction_spec=spec, cadence=normalized_cadence, source=source,
                    label=label or (probe_summary or {}).get("title"))
            except PermissionError as exc:
                return {"error": "crawl_request_rejected", "detail": str(exc)}
            s.commit()
        finally:
            s.close()
        out: dict = {
            "status": snap.get("status"),
            "mode": "list" if effective_item_selector else "single",
            "task": snap,
            "schedule": schedule_view(normalized_cadence) if normalized_cadence else None,
        }
        if effective_next_selector:
            out["pagination"] = {"next_selector": effective_next_selector,
                                 "max_pages": eff_max_pages}
        if probe_summary is not None:
            out["probe"] = probe_summary
        return out

    @mcp.tool(annotations=annotations_for("crawl_request_status"))
    def crawl_request_status(
        owner_kind: str | None = None,
        owner_id: str | None = None,
        task_id: int | None = None,
        limit: int = 50,
        offset: int = 0,
        include_result: bool = True,
    ) -> dict:
        """查看自己名下的云采集申请进度与结果（owner 作用域）。

        - 不传 ``task_id``：按创建时间倒序列出自己的申请/任务；
        - 传 ``task_id``：返回任务详情；默认同时附带已交付的数据结果（分页
          ``limit``/``offset``），``include_result=False`` 只看状态。
        只看得到当前登录身份（或部署允许的 owner）自己的任务；他人任务返回
        ``status='not_found'``。
        """
        owner, denied = _caller_owner(owner_kind, owner_id)
        if denied:
            return denied
        limit = max(1, min(int(limit), 1000))
        offset = max(0, int(offset))
        s = _session()
        try:
            if task_id is None:
                rows = list_crawl_tasks(
                    s, owner_kind=owner[0], owner_id=owner[1], limit=limit,
                )
                return {"count": len(rows), "tasks": rows}
            task = get_crawl_task(
                s, owner_kind=owner[0], owner_id=owner[1], task_id=int(task_id),
            )
            if task is None:
                return {"status": "not_found", "task_id": task_id}
            out: dict = {"task": task}
            if include_result:
                out["result"] = read_crawl_result(
                    s, owner_kind=owner[0], owner_id=owner[1],
                    task_id=int(task_id), limit=limit, offset=offset,
                )
            return out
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
