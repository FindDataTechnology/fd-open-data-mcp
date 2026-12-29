#!/usr/bin/env python3
"""Generate the per-tool scope map + the ops face declaration.

AI-native 改版 W0（`docs/ai-native-substrate.md`）的唯一真源是仓根
`tool-surface.json` 的 `tool_groups`：本脚本由它派生三样东西，避免手抄漂移：

1. `tool-surface.json` 的 `scopes`（词表）、`tool_scopes`（工具 → 所需 scope）与规则工具清单；
2. 随包发货的 `fd_open_data_mcp/tool-scopes.json`（运行时 authz 读它，wheel 里也有）；
3. 消费者面声明 `fd_open_data_mcp/tool-surface.consumer.json`（commercial 组，默认面）；
4. 运维面声明 `fd_open_data_mcp/tool-surface.ops.json`（internal 组，`FD_OPEN_DATA_FACE=ops`）。

映射规则（按级别与组，不按工具名逐个拍脑袋）：

- 组 `local_execution`（internal，仅本地节点/RPC）→ `data:crawl:request`；
- 其他 `level == "internal"` → `data:admin`（控制面，只对 operator / 服务主体开放）；
- `level == "commercial"`：
  - 组 `read` → `data:read`；
  - 组 `crawl_intake` → `data:crawl:request`。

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
CONSUMER_DECLARATION = PKG / "tool-surface.consumer.json"

SCHEMA_SCOPES = "mcp-tool-scopes/v1"

#: The finite scope vocabulary. 四个词，够用就不扩张——每多一个都要有人裁决它意味着什么。
SCOPES: dict[str, str] = {
    "data:read": "检索与取数：概念/实体/关系/语义/图谱/垂类读数、覆盖与数据统计、数据流读取。",
    "data:crawl:request": "提交并查看自己名下的抓取任务（crawl_intake，owner 作用域，只落库不抓取）。",
    "data:flow:write": "创建/更新自己名下的数据流与通知出口（owner 作用域，不触发执行）。",
    "data:admin": "控制面（ops face）：目录导入、绑定审核、策略/平台/scope/auth、刷新与排程（仅 operator / 服务主体）。",
}

OPS_DECLARATION_DESCRIPTION = (
    "ops face: internal control-plane and local-execution tools only. 运维/控制面与本地节点执行"
    "（operator / 服务主体）；agent 面（consumer）不可达。"
)

CONSUMER_DECLARATION_DESCRIPTION = (
    "consumer face: the built-in user surface — six unified read tools plus the cloud "
    "crawl-request capability (crawl_request / crawl_request_status). Control-plane, "
    "data-flow and legacy compatibility tools are not exposed."
)


def scope_for(level: str, group: str, tool: str, *, compatibility: bool = False) -> str:
    """One rule table, no per-tool exceptions.

    Shared surface contract only allows commercial/internal levels; legacy
    compatibility groups therefore carry ``level=internal`` plus
    ``compatibility=true`` and stay out of the ops face.
    """
    if compatibility:
        if level != "internal":
            raise SystemExit(
                f"compatibility group {group!r} must use level=internal, got {level!r}")
        if group == "legacy_read":
            return "data:read"
        if group == "legacy_crawl":
            return "data:crawl:request"
        if group == "legacy_data_flow":
            return "data:flow:write"
        raise SystemExit(f"no scope rule for legacy group {group!r}")
    if group == "local_execution":
        return "data:crawl:request"
    if level == "internal":
        return "data:admin"
    if group == "read":
        return "data:read"
    if group == "crawl_intake":
        return "data:crawl:request"
    raise SystemExit(
        f"no scope rule for {tool!r} (level={level!r}, group={group!r}); "
        "add the group to scope_for rather than guessing a scope"
    )


def derive(manifest: dict) -> dict:
    tool_scopes: dict[str, str] = {}
    ops_tools: list[dict] = []
    consumer_tools: list[dict] = []
    commercial_names: list[str] = []
    internal_names: list[str] = []
    for g in manifest.get("tool_groups", []) or []:
        level = g.get("level")
        group = g.get("group")
        compatibility = bool(g.get("compatibility")) or group.startswith("legacy_")
        notes = (g.get("notes") or "").strip() or f"{group} 组（{level}）"
        for t in g.get("tools", []) or []:
            if t in tool_scopes:
                raise SystemExit(f"tool {t!r} is listed twice in tool_groups")
            tool_scopes[t] = scope_for(level, group, t, compatibility=compatibility)
            if compatibility:
                pass  # compatibility-only: scoped but never listed on a face
            elif level == "internal":
                ops_tools.append({"name": t, "group": group, "why": notes})
                internal_names.append(t)
            else:
                consumer_tools.append({"name": t, "group": group, "why": notes})
                commercial_names.append(t)
    return {
        "scopes": SCOPES,
        "tool_scopes": dict(sorted(tool_scopes.items())),
        "ops_tools": ops_tools,
        "consumer_tools": consumer_tools,
        "commercial_names": sorted(commercial_names),
        "internal_names": sorted(internal_names),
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


def consumer_doc(derived: dict) -> dict:
    return {
        "schema": "mcp-tool-surface/v1",
        "server": "open-data-consumer",
        "entry_path": "/fd-open-data-mcp",
        "description": CONSUMER_DECLARATION_DESCRIPTION,
        "tools": derived["consumer_tools"],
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
    want_manifest["max_consumer_tools"] = len(derived["consumer_tools"])
    want_manifest["rules"] = dict(manifest.get("rules") or {})
    want_manifest["rules"]["commercial_tools"] = derived["commercial_names"]
    want_manifest["rules"]["internal_tools"] = derived["internal_names"]

    targets: list[tuple[Path, str, bool]] = [
        (MANIFEST, _dump(want_manifest), want_manifest != manifest),
        (PKG_SCOPES, _dump(scopes_doc(manifest, derived)), not PKG_SCOPES.is_file()
         or json.loads(PKG_SCOPES.read_text(encoding="utf-8")) != scopes_doc(manifest, derived)),
        (OPS_DECLARATION, _dump(ops_doc(derived)), not OPS_DECLARATION.is_file()
         or json.loads(OPS_DECLARATION.read_text(encoding="utf-8")) != ops_doc(derived)),
        (CONSUMER_DECLARATION, _dump(consumer_doc(derived)), not CONSUMER_DECLARATION.is_file()
         or json.loads(CONSUMER_DECLARATION.read_text(encoding="utf-8")) != consumer_doc(derived)),
    ]

    drift = [p for p, _, changed in targets if changed]
    if args.check:
        for p in drift:
            print(f"DRIFT: {p.relative_to(REPO)} is out of date — run scripts/gen_tool_scopes.py")
        if not drift:
            print(f"OK: scopes + consumer/ops declarations in sync "
                  f"({len(derived['tool_scopes'])} tools, {len(derived['consumer_tools'])} consumer, "
                  f"{len(derived['ops_tools'])} ops)")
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