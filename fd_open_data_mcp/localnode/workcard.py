"""把一条周期 CrawlTask 渲染成 FACET ``run-card/1``（ai-native-substrate W3）。

对照 paas-tide ``packages/facet-kernel/src/work.js::validateRunCard`` 的硬约束：

- ``schema`` 必须是 ``run-card/1``；
- ``input.prompt`` 必填字符串；``input.arguments`` 是 tool executor 传给
  MCP ``tools/call`` 的参数（kernel ``createToolExecutor`` 取
  ``task.card.input.arguments``）；
- ``deadline.seconds_max`` 必填正数（kernel 不编默认值）；
- ``acceptance`` 必填非空数组，每项 ``{id, kind∈EVIDENCE_KINDS, expect?}``；
- ``cadence`` 用 ``{cron, tz}``，**tz 必须显式**（这里只写 ``"UTC"``）；
- 顶层不得出现宿主句柄字段（executor / executorId / session / cell / pid …）。

卡片里没有 LLM 会话：``requires.kinds=["tool"]`` + capability ``crawl-run``，
对应宿主是 facet work 里的 tool executor（endpoint=本地 MCP HTTP，toolName=
本地执行工具）。宿主没注册这个 executor 时牌不会被领走——不会退化成开 LLM 会话。
"""
from __future__ import annotations

from fd_open_data_mcp.localnode.schedule import (
    cadence_with_tz,
    schedule_view,
)

RUN_CARD_SCHEMA = "run-card/1"
CRAWL_RUN_CAPABILITY = "crawl-run"
DEFAULT_DEADLINE_SECONDS = 900
EVIDENCE_KINDS = (
    "artifact-exists", "command-succeeds", "output-contains",
    "file-contains", "exit-code", "llm-judged",
)
#: facet kernel ``CARD_FORBIDDEN_FIELDS`` 的同集合副本——卡片里出现即非法。
FORBIDDEN_CARD_FIELDS = (
    "sessionId", "session", "cell", "cellId", "home", "homeDir",
    "executor", "executorId", "pid", "hostHandle",
)
CADENCE_KINDS = ("cron", "at", "every")


def crawl_task_card(task: dict, *, now=None, capability: str = CRAWL_RUN_CAPABILITY,
                    seconds_max: int = DEFAULT_DEADLINE_SECONDS, tz: str | None = None) -> dict | None:
    """周期任务 → ``run-card/1``；一次性任务（无 cadence）返回 ``None``。"""
    cadence = cadence_with_tz(task.get("cadence"))
    if cadence is None:
        return None
    task_id = task.get("id")
    label = task.get("label") or task.get("source") or f"task-{task_id}"
    view = schedule_view(task.get("cadence"), now=now, tz=tz)
    return {
        "schema": RUN_CARD_SCHEMA,
        "id": f"fd-crawl-task-{task_id}",
        "title": f"本地采集：{label}",
        "input": {
            "prompt": (
                f"执行本地采集任务 #{task_id}（{label}），排期 {view['human']}；"
                f"owner={task.get('owner_kind')}/{task.get('owner_id')}。"
            ),
            "arguments": {
                "owner_kind": task.get("owner_kind"),
                "owner_id": task.get("owner_id"),
                "task_id": task_id,
            },
        },
        "requires": {"kinds": ["tool"], "capabilities": [capability]},
        "acceptance": [
            {"id": "crawl-delivered", "kind": "output-contains", "expect": "delivered"},
        ],
        "deadline": {"seconds_max": int(seconds_max)},
        "cadence": cadence,
    }


def validate_card(card: dict) -> list[str]:
    """镜像 facet kernel ``validateRunCard`` 的最小校验；返回问题列表（空 = 合法）。"""
    problems: list[str] = []
    if not isinstance(card, dict):
        return ["card must be an object"]
    if card.get("schema") != RUN_CARD_SCHEMA:
        problems.append(f"schema must be {RUN_CARD_SCHEMA!r}")
    for key in FORBIDDEN_CARD_FIELDS:
        if key in card:
            problems.append(f"forbidden host-handle field {key!r}")
    inp = card.get("input")
    if not isinstance(inp, dict) or not isinstance(inp.get("prompt"), str) or not inp["prompt"].strip():
        problems.append("input.prompt must be a non-empty string")
    deadline = card.get("deadline")
    seconds = deadline.get("seconds_max") if isinstance(deadline, dict) else None
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds <= 0:
        problems.append("deadline.seconds_max must be a positive number")
    acceptance = card.get("acceptance")
    if not isinstance(acceptance, list) or not acceptance:
        problems.append("acceptance must be a non-empty array")
    else:
        for i, item in enumerate(acceptance):
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
                problems.append(f"acceptance[{i}] needs a string id")
                continue
            if item.get("kind") not in EVIDENCE_KINDS:
                problems.append(f"acceptance[{i}].kind {item.get('kind')!r} is not an evidence kind")
    requires = card.get("requires")
    if requires is not None:
        if not isinstance(requires, dict):
            problems.append("requires must be an object")
        else:
            kinds = requires.get("kinds", [])
            if not isinstance(kinds, list) or any(k not in ("tool", "harness") for k in kinds):
                problems.append("requires.kinds must be a subset of ['tool', 'harness']")
    cadence = card.get("cadence")
    if cadence is not None:
        if not isinstance(cadence, dict) or not cadence.get("cron") or not cadence.get("tz"):
            problems.append("cadence must carry an explicit {cron, tz} (tz is required by the kernel)")
    return problems