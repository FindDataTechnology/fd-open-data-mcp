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
        "description: \"Open-data face: read/search/concept tools plus owner-scoped self-serve crawl intake (probe -> request -> local run-due).\"",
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
description: Open-data toolkit (fd-open-data-mcp) — search concepts, read verified series, query the layered data contract, and set up owner-scoped self-serve crawls (probe → request → local run-due).
---

# fd-open-data（开放数据面）

工具来自 **fd-open-data-mcp** 的 consumer 面（{tool_count} 个工具，scope `data:read` + `data:crawl:request`）。
`fd-mcp-registry` 的 gateway face 见 `faces/open-data.yaml`（面名 `open-data`，网关 scope `mcp-open-data-execute`，登记后由运维启用）。

## 什么时候用哪个

| 想做什么 | 工具 |
|---|---|
| 模糊找概念/实体 | `ai_search`（只调一次；不要和 semantic_search 等并排重复调） |
| 已知实体代码取数 | `read` / `read_series` / `price_series` / 垂类读数 |
| 看分层数据集的健康/可信度 | 运维面 `dataset_health` / `dataset_query`（`trust.verdict` ∈ pass/fail/inconclusive/stale/unverified） |
| 给一个 URL 建自助采集 | `source_probe` → `source_request` |
| 看自己的采集任务 / 取回数据 | `crawl_tasks` / `crawl_task` / `crawl_result` |
| 记/查数据流 | `data_flow_*` / `notify` |

## 规则（容易踩的坑）

1. **排期永远是 UTC 入库、人话展示**：`source_request(cadence=…)` 收 `hourly`/`daily`/`weekly`
   或 5 段 UTC cron；返回的 `schedule.human` 已经是「每天 22:00 UTC（Asia/Shanghai 次日 06:00）」
   这种两套时钟的人话——**不要把 cron 原样转给用户**。
2. **先 probe 再 request**：`source_probe(url)` 会过安全闸（scheme/字面 IP/DNS/重定向逐跳/robots），
   返回 `tables`、`field_candidates` 和 `suggested_extraction_spec`。被拒（`ok=false`）就停下，
   不要换个 URL 硬试；`needs_fields=true` 时让用户给字段，不要硬造规则。
3. **执行在本地节点**：`source_request`/`crawl_request` 只落任务（owner 作用域、自己的 custody）；
   真正抓取由本地节点 `python -m fd_open_data_mcp.localnode run-due`（或 facet work 的 tool executor）
   按排期执行，结果写 `runs.jsonl` 账本，用 `crawl_result(task_id)` 读回。
4. **口径约定一次记下、下次取数生效**：`convention_record(concept, kind=…)`
   - `prefer_dataset` + `params.dataset_id` —— 换绑定数据集；
   - `round` + `params.digits` —— rows.value 四舍五入；
   - `note`（默认）—— advisory，随信封回显。
   下次 `dataset_query(concept)` 的信封 `conventions[]` 会写明 `applied` 与 `reason`。
5. **可信度看 `trust.verdict`**：`unverified` 不是「可信」，`stale` 是「判定针对旧版本」；
   没判定时不要声称通过。
6. **身份**：owner 参数必须在部署允许集内（`FD_INTAKE_OWNER_IDS`），传错会得到 `forbidden`；
   被安全闸拒的目标 `status='blocked'` 且零请求。
"""


def render_skill() -> str:
    consumer = json.loads(CONSUMER.read_text(encoding="utf-8"))
    return SKILL_TEMPLATE.format(tool_count=len(consumer["tools"]))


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