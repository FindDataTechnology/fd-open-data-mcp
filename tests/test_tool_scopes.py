"""Per-tool scope map + ops face (ai-native-substrate W0).

四条不变量，每一条对应一种会静默出错的漂移：

1. 生成器与产物同步：`scripts/gen_tool_scopes.py --check` 必须绿（手改 manifest
   不同步工具表 = 运行时拿到旧 scope）。
2. 每个 manifest 工具恰好一个已知 scope；词表外/漏配即红。
3. 面与 scope 互相对齐：consumer 面不含 `data:admin`；ops 面 == internal 组（控制面 + 本地执行）；legacy 组只留兼容 scope、不进任何面。
4. 随包 `tool-scopes.json` 与仓根 manifest 一致（wheel 里读它做 authz，不能漂）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from fd_open_data_mcp import public_face
from fd_open_data_mcp.public_face import (
    DEFAULT_CONSUMER_DECLARATION,
    DEFAULT_OPS_DECLARATION,
    apply_face,
    declared_tool_names,
    load_public_declaration,
    registered_tool_names,
)

REPO = Path(__file__).resolve().parents[1]
MANIFEST = json.loads((REPO / "tool-surface.json").read_text(encoding="utf-8"))
PKG_SCOPES = json.loads(
    (REPO / "fd_open_data_mcp" / "tool-scopes.json").read_text(encoding="utf-8")
)

ADMIN = "data:admin"
AGENT_SCOPES = {"data:read", "data:crawl:request", "data:flow:write"}


def _manifest_tools() -> dict[str, str]:
    """Effective level: compatibility groups behave as the legacy tier.

    The shared surface contract only permits commercial/internal levels, so
    legacy compatibility groups are declared as internal + compatibility=true
    and mapped back to "legacy" for face/scope assertions.
    """
    out: dict[str, str] = {}
    for g in MANIFEST["tool_groups"]:
        level = (
            "legacy"
            if g.get("compatibility") or str(g.get("group", "")).startswith("legacy_")
            else g["level"]
        )
        for t in g["tools"]:
            out[t] = level
    return out


def test_generated_files_are_in_sync():
    proc = subprocess.run(
        [sys.executable, str(REPO / "scripts" / "gen_tool_scopes.py"), "--check"],
        capture_output=True,
        text=True,
        cwd=str(REPO),
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_every_tool_has_exactly_one_known_scope():
    tools = _manifest_tools()
    scopes = MANIFEST.get("tool_scopes") or {}
    vocab = MANIFEST.get("scopes") or {}
    assert set(scopes) == set(tools), (
        f"tool_scopes 与 tool_groups 不一致：多 {sorted(set(scopes) - set(tools))}，"
        f"漏 {sorted(set(tools) - set(scopes))}"
    )
    unknown = {t: s for t, s in scopes.items() if s not in vocab}
    assert not unknown, f"scope 不在词表里：{unknown}"
    # 级别 ↔ scope 的一致性：internal 必须 admin（本地执行例外见单独断言）；
    # commercial 只能拿 agent scope；legacy 保留历史 scope 但不进任何 face 声明。
    for t, level in tools.items():
        if level == "internal":
            if t == "crawl_run_task":
                assert scopes[t] == "data:crawl:request"
            else:
                assert scopes[t] == ADMIN, f"{t} 是 internal 组却拿到 {scopes[t]}"
        elif level == "commercial":
            assert scopes[t] in AGENT_SCOPES, f"{t} 是 commercial 组却拿到 {scopes[t]}"
        else:
            assert level == "legacy" and scopes[t] in vocab, f"{t} 未知级别 {level}"


def test_package_scope_table_matches_manifest():
    """Wheel 里带的是 fd_open_data_mcp/tool-scopes.json；不能和仓根 manifest 漂。"""
    assert PKG_SCOPES["schema"] == "mcp-tool-scopes/v1"
    assert PKG_SCOPES["scopes"] == MANIFEST["scopes"]
    assert PKG_SCOPES["tools"] == MANIFEST["tool_scopes"]


def test_consumer_face_carries_no_admin_tool():
    doc = load_public_declaration(DEFAULT_CONSUMER_DECLARATION)
    scopes = MANIFEST["tool_scopes"]
    bad = [t for t in declared_tool_names(doc) if scopes.get(t) == ADMIN]
    assert not bad, f"consumer 面出现 data:admin 工具：{bad}"


def test_ops_face_is_exactly_the_internal_set():
    doc = load_public_declaration(DEFAULT_OPS_DECLARATION)
    ops = set(declared_tool_names(doc))
    internal = {t for t, level in _manifest_tools().items() if level == "internal"}
    assert ops == internal, (
        f"ops 面与 internal 集不一致：多 {sorted(ops - internal)}，漏 {sorted(internal - ops)}"
    )
    assert "crawl_run_task" in ops


def test_faces_apply_to_the_runtime(tmp_path):
    import importlib

    from fd_open_data_mcp import server as server_module

    consumer_doc = load_public_declaration(DEFAULT_CONSUMER_DECLARATION)
    ops_doc = load_public_declaration(DEFAULT_OPS_DECLARATION)

    importlib.reload(server_module)
    full = set(registered_tool_names(server_module.mcp))
    kept_consumer = set(apply_face(server_module.mcp, "consumer"))
    assert kept_consumer == set(declared_tool_names(consumer_doc))
    assert len(kept_consumer) == 8
    assert not (kept_consumer & set(declared_tool_names(ops_doc)))

    importlib.reload(server_module)
    kept_ops = set(apply_face(server_module.mcp, "ops"))
    assert kept_ops == set(declared_tool_names(ops_doc))
    legacy = {t for t, level in _manifest_tools().items() if level == "legacy"}
    assert kept_consumer | kept_ops | legacy == full, "consumer + ops + legacy 兼容名必须正好是完整注册集"
    assert not (legacy & (kept_consumer | kept_ops))

    importlib.reload(server_module)
    try:
        apply_face(server_module.mcp, "full")
    except public_face.FaceConfigError:
        pass
    else:
        raise AssertionError("full face must be rejected")

    assert public_face.resolve_face("ops") == "ops"