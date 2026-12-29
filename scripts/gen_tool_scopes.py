#!/usr/bin/env python3
"""Generate the per-tool scope map + consumer/local face declarations.

真源是仓根 `tool-surface.json` 的 `tool_groups`：本脚本由它派生产物，避免手抄漂移：

1. `tool-surface.json` 的 `scopes`（词表）、`tool_scopes`（工具 → 所需 scope）与规则工具清单；
2. 随包发货的 `fd_open_data_mcp/tool-scopes.json`（运行时 authz 读它，wheel 里也有）；
3. 消费者面声明 `fd_open_data_mcp/tool-surface.consumer.json`（commercial 组，默认面，8 个）；
4. 本地执行面声明 `fd_open_data_mcp/tool-surface.local.json`（仅 `crawl_run_task`，`FD_OPEN_DATA_FACE=local`）。

映射规则（按级别与组，不按工具名逐个拍脑袋）：

- 组 `local_execution`（internal，仅本地节点/RPC）→ `data:admin`（本地执行仅服务主体可调）；
- 其他 `level == "internal"` → 报错：管理面能力不再注册成 MCP 工具；
- `level == "commercial"`：
  - 组 `read` → `data:read`；
  - 组 `crawl_intake` → `data:crawl:request`。

用法::

    python scripts/gen_tool_scopes.py           # 写入产物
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
LOCAL_DECLARATION = PKG / "tool-surface.local.json"
CONSUMER_DECLARATION = PKG / "tool-surface.consumer.json"

SCHEMA_SCOPES = "mcp-tool-scopes/v1"

#: The finite scope vocabulary. 三个词，够用就不扩张——每多一个都要有人裁决它意味着什么。
SCOPES: dict[str, str] = {
    "data:read": "检索与取数：概念/实体/关系/语义/图谱/垂类读数、覆盖与数据统计。",
    "data:crawl:request": "提交并查看自己名下的抓取任务（crawl_intake，owner 作用域，只落库不抓取）。",
    "data:admin": "本地执行（local face）：crawl_run_task，仅本地节点 / POST /local/rpc 执行 crawl task（仅服务主体 / 本地回环）。",
}

LOCAL_DECLARATION_DESCRIPTION = (
    "local face: the single local-node execution hook crawl_run_task used by POST /local/rpc "
    "（facet work tool executor / 本地节点；不面向 consumers）。"
)

CONSUMER_DECLARATION_DESCRIPTION = (
    "consumer face: the built-in user surface — six unified read tools plus the cloud "
    "crawl-request capability (crawl_request / crawl_request_status). Control-plane "
    "tools are not exposed."
)


def scope_for(level: str, group: str, tool: str) -> str:
    """One rule table, no per-tool exceptions.

    The manifest only lists tools that belong to a live face. Retired
    compatibility groups were removed from ``tool_groups`` and are not
    registered at all.
    """
    if group == "local_execution":
        return "data:admin"
    if level == "internal":
        raise SystemExit(
            f"internal group {group!r} (tool {tool!r}) must not be a live MCP tool; "
            "management/control functions stay internal Python APIs (panel/CLI)"
        )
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
    local_tools: list[dict] = []
    consumer_tools: list[dict] = []
    commercial_names: list[str] = []
    internal_names: list[str] = []
    for g in manifest.get("tool_groups", []) or []:
        level = g.get("level")
        group = g.get("group")
        if g.get("compatibility") or group.startswith("legacy_"):
            raise SystemExit(
                f"group {group!r} is marked legacy/compatibility; retired tool names "
                "must not remain in tool_groups"
            )
        notes = (g.get("notes") or "").strip() or f"{group} 组（{level}）"
        for t in g.get("tools", []) or []:
            if t in tool_scopes:
                raise SystemExit(f"tool {t!r} is listed twice in tool_groups")
            tool_scopes[t] = scope_for(level, group, t)
            if level == "internal":
                local_tools.append({"name": t, "group": group, "why": notes})
                internal_names.append(t)
            else:
                consumer_tools.append({"name": t, "group": group, "why": notes})
                commercial_names.append(t)
    return {
        "scopes": SCOPES,
        "tool_scopes": dict(sorted(tool_scopes.items())),
        "local_tools": local_tools,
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


def local_doc(derived: dict) -> dict:
    return {
        "schema": "mcp-tool-surface/v1",
        "server": "open-data-local",
        "entry_path": "/fd-open-data-mcp",
        "description": LOCAL_DECLARATION_DESCRIPTION,
        "tools": derived["local_tools"],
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
        (LOCAL_DECLARATION, _dump(local_doc(derived)), not LOCAL_DECLARATION.is_file()
         or json.loads(LOCAL_DECLARATION.read_text(encoding="utf-8")) != local_doc(derived)),
        (CONSUMER_DECLARATION, _dump(consumer_doc(derived)), not CONSUMER_DECLARATION.is_file()
         or json.loads(CONSUMER_DECLARATION.read_text(encoding="utf-8")) != consumer_doc(derived)),
    ]

    drift = [p for p, _, changed in targets if changed]
    if args.check:
        for p in drift:
            print(f"DRIFT: {p.relative_to(REPO)} is out of date — run scripts/gen_tool_scopes.py")
        if not drift:
            print(f"OK: scopes + consumer/local declarations in sync "
                  f"({len(derived['tool_scopes'])} tools, {len(derived['consumer_tools'])} consumer, "
                  f"{len(derived['local_tools'])} local)")
        return 1 if drift else 0

    for path, body, changed in targets:
        if changed:
            path.write_text(body, encoding="utf-8")
            print(f"wrote {path.relative_to(REPO)}")
    print(f"scopes: {len(derived['scopes'])}; tools: {len(derived['tool_scopes'])}; "
          f"local tools: {len(derived['local_tools'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())