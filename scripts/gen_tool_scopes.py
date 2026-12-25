#!/usr/bin/env python3
"""Generate the per-tool scope map + the ops face declaration.

AI-native 改版 W0（`docs/ai-native-substrate.md`）的唯一真源是仓根
`tool-surface.json` 的 `tool_groups`：本脚本由它派生三样东西，避免手抄漂移：

1. `tool-surface.json` 的 `scopes`（词表）与 `tool_scopes`（工具 → 所需 scope）；
2. 随包发货的 `fd_open_data_mcp/tool-scopes.json`（运行时 authz 读它，wheel 里也有）；
3. 运维面声明 `fd_open_data_mcp/tool-surface.ops.json`（internal 组，`FD_OPEN_DATA_FACE=ops`）。

映射规则（按级别与组，不按工具名逐个拍脑袋）：

- `level == "internal"` → `data:admin`（控制面，只对 operator / 服务主体开放）；
- `level == "commercial"`：
  - 组 `read` → `data:read`；
  - 组 `crawl_intake` → `data:crawl:request`；
  - 组 `data_flow`：create/update/notify → `data:flow:write`，list/get/deliveries → `data:read`。

用法::

    python scripts/gen_tool_scopes.py           # 写入三份产物
    python scripts/gen_tool_scopes.py --check   # 只对拍，有漂移退出 1（CI 用）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
MANIFEST = REPO / "tool-surface.json"
PKG = REPO / "fd_open_data_mcp"
PKG_SCOPES = PKG / "tool-scopes.json"
OPS_DECLARATION = PKG / "tool-surface.ops.json"

SCHEMA_SCOPES = "mcp-tool-scopes/v1"

#: The finite scope vocabulary. 四个词，够用就不扩张——每多一个都要有人裁决它意味着什么。
SCOPES: dict[str, str] = {
    "data:read": "检索与取数：概念/实体/关系/语义/图谱/垂类读数、覆盖与数据统计、数据流读取。",
    "data:crawl:request": "提交并查看自己名下的抓取任务（crawl_intake，owner 作用域，只落库不抓取）。",
    "data:flow:write": "创建/更新自己名下的数据流与通知出口（owner 作用域，不触发执行）。",
    "data:admin": "控制面（ops face）：目录导入、绑定审核、策略/平台/scope/auth、刷新与排程（仅 operator / 服务主体）。",
}

#: data_flow 组里属于「读」的那几个；其余（create/update/notify）是写。
DATA_FLOW_READ_TOOLS = frozenset({"data_flow_list", "data_flow_get", "data_flow_deliveries"})

OPS_DECLARATION_DESCRIPTION = (
    "ops face: internal control-plane tools only. 运维/控制面（operator + 服务主体）；"
    "agent 面（consumer）不可达。配对 `tool_scopes` 里的 data:admin。"
)


def scope_for(level: str, group: str, tool: str) -> str:
    """One rule table, no per-tool exceptions."""
    if level == "internal":
        return "data:admin"
    if group == "read":
        return "data:read"
    if group == "crawl_intake":
        return "data:crawl:request"
    if group == "data_flow":
        return "data:read" if tool in DATA_FLOW_READ_TOOLS else "data:flow:write"
    raise SystemExit(
        f"no scope rule for {tool!r} (level={level!r}, group={group!r}); "
        "add the group to scope_for rather than guessing a scope"
    )


def derive(manifest: dict) -> dict:
    tool_scopes: dict[str, str] = {}
    ops_tools: list[dict] = []
    for g in manifest.get("tool_groups", []) or []:
        level = g.get("level")
        group = g.get("group")
        notes = (g.get("notes") or "").strip() or f"{group} 组（{level}）"
        for t in g.get("tools", []) or []:
            if t in tool_scopes:
                raise SystemExit(f"tool {t!r} is listed twice in tool_groups")
            tool_scopes[t] = scope_for(level, group, t)
            if level == "internal":
                ops_tools.append({"name": t, "group": group, "why": notes})
    return {
        "scopes": SCOPES,
        "tool_scopes": dict(sorted(tool_scopes.items())),
        "ops_tools": ops_tools,
    }


def scopes_doc(manifest: dict, derived: dict) -> dict:
    return {
        "schema": SCHEMA_SCOPES,
        "server": manifest.get("server", "fd-open-data-mcp"),
        "scopes": derived["scopes"],
        "tools": derived["tool_scopes"],
    }


def ops_doc(derived: dict) -> dict:
    return {
        "schema": "mcp-tool-surface/v1",
        "server": "open-data-ops",
        "entry_path": "/fd-open-data-mcp",
        "description": OPS_DECLARATION_DESCRIPTION,
        "tools": derived["ops_tools"],
    }


def _dump(doc: dict) -> str:
    return json.dumps(doc, ensure_ascii=False, indent=2) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="only compare; exit 1 on drift")
    args = ap.parse_args(argv)

    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    derived = derive(manifest)

    want_manifest = dict(manifest)
    want_manifest["scopes"] = derived["scopes"]
    want_manifest["tool_scopes"] = derived["tool_scopes"]

    targets: list[tuple[Path, str, bool]] = [
        (MANIFEST, _dump(want_manifest), manifest.get("scopes") != derived["scopes"]
         or manifest.get("tool_scopes") != derived["tool_scopes"]),
        (PKG_SCOPES, _dump(scopes_doc(manifest, derived)), not PKG_SCOPES.is_file()
         or json.loads(PKG_SCOPES.read_text(encoding="utf-8")) != scopes_doc(manifest, derived)),
        (OPS_DECLARATION, _dump(ops_doc(derived)), not OPS_DECLARATION.is_file()
         or json.loads(OPS_DECLARATION.read_text(encoding="utf-8")) != ops_doc(derived)),
    ]

    drift = [p for p, _, changed in targets if changed]
    if args.check:
        for p in drift:
            print(f"DRIFT: {p.relative_to(REPO)} is out of date — run scripts/gen_tool_scopes.py")
        if not drift:
            print(f"OK: scopes + ops declaration in sync ({len(derived['tool_scopes'])} tools, "
                  f"{len(derived['ops_tools'])} ops tools)")
        return 1 if drift else 0

    for path, body, changed in targets:
        if changed:
            path.write_text(body, encoding="utf-8")
            print(f"wrote {path.relative_to(REPO)}")
    print(f"scopes: {len(derived['scopes'])}; tools: {len(derived['tool_scopes'])}; "
          f"ops tools: {len(derived['ops_tools'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())