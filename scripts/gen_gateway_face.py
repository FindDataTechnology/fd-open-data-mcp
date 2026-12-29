#!/usr/bin/env python3
"""Generate the gateway face draft + FACET pack skill for the consumer surface (W4).

Input is the consumer face declaration that ships with the package
(``fd_open_data_mcp/tool-surface.consumer.json``) — the same file the consumer
face actually serves, so the gateway face can never drift from it.

Outputs (committed, checked by ``--check`` in tests):

1. ``faces/open-data.yaml`` — a ``faces/*.yaml`` entry for fd-mcp-registry in
   the gateway's own manifest vocabulary (``face: open-data``, gateway scope
   ``mcp-open-data-execute``, ``is_enabled: false`` until the backend
   ``/fd-open-data-mcp`` is registered there and the scope is granted). The
   tool list is one line per commercial tool from the consumer declaration;
   the in-service data scopes remain checked by GrantAuthMiddleware.
2. ``skills/fd-open-data/SKILL.md`` — the agent-facing skill text (what to
   call, in which order, and the rules that are easy to get wrong: UTC cron is
   never shown raw, probe before request, conventions apply on next query).

Usage::

    python scripts/gen_gateway_face.py           # write both
    python scripts/gen_gateway_face.py --check   # exit 1 on drift
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PKG = REPO / "fd_open_data_mcp"
CONSUMER = PKG / "tool-surface.consumer.json"
MANIFEST = REPO / "tool-surface.json"
FACE_OUT = REPO / "faces" / "open-data.yaml"
SKILL_OUT = REPO / "skills" / "fd-open-data" / "SKILL.md"

#: Gateway face id -> the gateway serves it at ``/virtual/open-data``.
FACE_NAME = "open-data"
BACKEND = "/fd-open-data-mcp"
#: Gateway-side scope vocabulary: ``mcp-<face>-execute`` (same shape as
#: ``mcp-quant-execute``). One scope per face; the gateway checks this on the
#: caller's key scopes, fd-open-data-mcp's own GrantAuthMiddleware checks the
#: finer data:read / data:crawl:request grant scopes inside the service.
GATEWAY_SCOPE = f"mcp-{FACE_NAME}-execute"
#: The consumer face only needs two of the four scopes: read + crawl request.
CONSUMER_SCOPES = ("data:read", "data:crawl:request")


def render_face() -> str:
    consumer = json.loads(CONSUMER.read_text(encoding="utf-8"))
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    vocab = set(manifest.get("scopes", {}))
    missing = [s for s in CONSUMER_SCOPES if s not in vocab]
    if missing:
        raise SystemExit(f"consumer scopes not in tool-surface.json scopes: {missing}")
    tools = consumer["tools"]
    if len(tools) != manifest["max_consumer_tools"]:
        raise SystemExit(
            f"consumer declaration has {len(tools)} tools, manifest budget is "
            f"{manifest['max_consumer_tools']} — regenerate the declaration first"
        )
    lines = [
        "# Open-data face for fd-mcp-registry (generated file; do not hand-edit).",
        "#",
        "# Source of truth for the tool list: fd_open_data_mcp/tool-surface.consumer.json",
        "# (the exact set the consumer face serves, matching tool-surface.json",
        "# rules.commercial_tools). Regenerate: python scripts/gen_gateway_face.py",
        "#",
        "# required_scopes is the GATEWAY vocabulary (mcp-<face>-execute), checked by the",
        "# gateway against the caller key's scopes; the finer data:read /",
        "# data:crawl:request checks live inside fd-open-data-mcp (GrantAuthMiddleware,",
        "# tool-scopes.json) on the delegation grant.",
        "# is_enabled stays false until (1) the backend /fd-open-data-mcp is registered in",
        "# the gateway registry, (2) callers are granted mcp-open-data-execute, and",
        "# (3) scripts/import_faces.py --apply is run by an operator.",
        f"face: {FACE_NAME}",
        "server_name: Open Data",
        "description: \"Open-data consumer face: unified six read tools (capabilities/discover/list/get/read/coverage) plus built-in cloud crawl request (crawl_request/crawl_request_status).\"",
        "audience: line-customer",
        "exposure: internal",
        "brand_policy:",
        "  strip_provenance: false",
        "required_scopes:",
        f"  - {GATEWAY_SCOPE}",
        "is_enabled: false",
        "tools:",
    ]
    for item in tools:
        name = item["name"]
        lines.append(f"  - {{backend: {BACKEND}, tool_name: {name}, alias: {name}}}")
    return "\n".join(lines) + "\n"


SKILL_TEMPLATE = """---
name: fd-open-data
description: Open-data toolkit (fd-open-data-mcp) — six unified read tools for concepts/entities/series and vertical datasets (hotel/restaurant/flower), plus built-in cloud crawl deployment requests (apply, track, read delivered rows).
---

# fd-open-data（开放数据面）

工具来自 **fd-open-data-mcp** 默认 consumer 面（{tool_count} 个工具）：
- 统一六读工具（scope `data:read`）：`capabilities` / `discover` / `list` / `get` / `read` / `coverage`
- 内置云采集申请（scope `data:crawl:request`）：`crawl_request` / `crawl_request_status`

旧工具名（`ai_search` / `hotel_*` / `source_probe` 等）不再出现在 `tools/list`，不要凭记忆调用。

## 什么时候用哪个

| 想做什么 | 怎么调 |
|---|---|
| 看支持哪些 kind / 字段 | `capabilities()` |
| 模糊找概念/实体 | `discover(query="...")`（只调一次，不要并发 fan-out） |
| 看概念/实体/垂类宇宙 | `list(kind="concept"|"entity"|"hotel"|"restaurant"|"flower", filters={...})` |
| 按代码取一个实体/公司 | `get(kind="entity", identity={{"entity_type":"stock","code":"600519"}})` |
| 读常规指标序列 | `read(kind="observation", identity={{"concept_id":1,"entity_type":"country","entity_id":1}}, filters={{"start":"...","end":"..."}})` |
| 读酒店 KPI / 酒店序列 | `read(kind="hotel_kpi", identity={{"company_code":"...","metric":"..."}})`；`read(kind="hotel_series", identity={{"code":"hotel...."}}, filters={{"start":"...","end":"..."}})` |
| 看酒店/餐饮/花卉事件与财务 | `list(kind="hotel_event"|"restaurant_event"|"restaurant_financial"|"flower_financial", filters={...})` |
| 看覆盖与缺口 | `coverage(kind=..., identity=..., filters=...)` |
| 申请云平台代部署爬虫 | `crawl_request(target_url="https://...", cadence="daily")`（只需给 URL，平台自动 probe 并生成字段建议） |
| 看自己的申请进度 / 取回数据 | `crawl_request_status()` 或 `crawl_request_status(task_id=..., include_result=True)` |

## 规则（容易踩的坑）

1. **先看 capabilities**：kind、filter、identity 字段以 `capabilities()` 返回为准；不要猜旧工具名。
2. **云采集是内置能力**：用户不需要会写爬虫、也不需要有电脑。登录调用带 delegation grant 时，
   `grant.sub` 自动成为 owner（默认 `owner_kind=wire`），用户无需自报身份；共享 bearer/旧部署
   仍兼容显式 `owner_kind`/`owner_id` 并校验部署允许集。先 probe 再 request：只给 `target_url` 就会自动建申请；
   `dry_run=True` 可只拿 probe 证据（tables / field_candidates / suggested_extraction_spec），不建任务。
3. **排期永远是 UTC 入库、人话展示**：`crawl_request(cadence=...)` 收 `hourly`/`daily`/`weekly`
   或 5 段 UTC cron；返回的 `schedule.human` 已经是「每天 22:00 UTC（Asia/Shanghai 次日 06:00）」
   这种两套时钟的人话——**不要把 cron 原样转给用户**。
4. **被安全闸拒绝就停下**：probe 返回 `ok=false` 或申请 `status='blocked'` 时不要换 URL 硬试；
   `needs_fields=true` 时让用户给字段，不要硬造规则。申请只写调用者自己的 custody，不写 canonical。
5. **覆盖别编造**：`coverage()` / 垂类结果的 `unavailable` 与 `gaps` 是事实，要原样告知用户；
   没有行就说未取得，不补零不外推。
6. **数据范围**：公开面（public）只暴露同样六个读工具并强制 verified+非废弃概念；云采集申请与
   垂类内部数据只在登录后的 consumer 面可用。
"""



def render_skill() -> str:
    consumer = json.loads(CONSUMER.read_text(encoding="utf-8"))
    return SKILL_TEMPLATE.replace("{tool_count}", str(len(consumer["tools"])))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="only verify committed files match")
    args = parser.parse_args(argv)
    outputs = {FACE_OUT: render_face(), SKILL_OUT: render_skill()}
    drift = []
    for path, content in outputs.items():
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != content:
                drift.append(str(path.relative_to(REPO)))
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            print(f"wrote {path.relative_to(REPO)}")
    if drift:
        print("DRIFT: " + ", ".join(drift), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())