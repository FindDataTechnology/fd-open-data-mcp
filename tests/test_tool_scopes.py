"""Per-tool scope map + ops face (ai-native-substrate W0).

四条不变量，每一条对应一种会静默出错的漂移：

1. 生成器与产物同步：`scripts/gen_tool_scopes.py --check` 必须绿（手改 manifest
   不同步工具表 = 运行时拿到旧 scope）。
2. 每个 manifest 工具恰好一个已知 scope；词表外/漏配即红。
3. 面与 scope 互相对齐：consumer 面不含 `data:admin`；ops 面 == internal 组（控制面 + 本地执行）；历史兼容组已从 manifest 删除，不注册任何面。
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
AGENT_SCOPES = {"data:read", "data:crawl:request"}


def _manifest_tools() -> dict[str, str]:
    """Tool -> declared level (commercial/internal) for the 73 live tools."""
    out: dict[str, str] = {}
    for g in MANIFEST["tool_groups"]:
        for t in g["tools"]:
            out[t] = g["level"]
    return out


def test_manifest_has_no_retired_compatibility_groups():
    banned = [
        g["group"] for g in MANIFEST["tool_groups"]
        if g.get("compatibility") or str(g.get("group", "")).startswith("legacy_")
    ]
    assert not banned, f"历史兼容组应已删除：{banned}"
    assert len(_manifest_tools()) == 73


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
    # commercial 只能拿 agent scope。
    for t, level in tools.items():
        if level == "internal":
            if t == "crawl_run_task":
                assert scopes[t] == "data:crawl:request"
            else:
                assert scopes[t] == ADMIN, f"{t} 是 internal 组却拿到 {scopes[t]}"
        elif level == "commercial":
            assert scopes[t] in AGENT_SCOPES, f"{t} 是 commercial 组却拿到 {scopes[t]}"
        else:
            raise AssertionError(f"{t} 未知级别 {level}")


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


def test_faces_register_only_their_declared_tools():
    """Reload the server under each face and verify the live provider set.

    The proxy registers tools at decoration time, so consumer=8, public=6,
    ops=65. There is no post-registration trimming and no hidden legacy tier.
    """
    import importlib
    import os

    from fd_open_data_mcp import server as server_module

    docs = {
        "consumer": set(declared_tool_names(load_public_declaration(DEFAULT_CONSUMER_DECLARATION))),
        "public": set(declared_tool_names(load_public_declaration())),
        "ops": set(declared_tool_names(load_public_declaration(DEFAULT_OPS_DECLARATION))),
    }
    assert len(docs["consumer"]) == 8
    assert len(docs["public"]) == 6
    assert len(docs["ops"]) == 65
    assert docs["public"] <= docs["consumer"]
    assert not (docs["consumer"] & docs["ops"])
    assert docs["consumer"] | docs["ops"] == set(_manifest_tools())

    original = os.environ.get(public_face.FACE_ENV)
    try:
        for face in ("consumer", "public", "ops"):
            os.environ[public_face.FACE_ENV] = face
            m = importlib.reload(server_module).mcp
            live = set(registered_tool_names(m))
            assert live == docs[face], (
                f"{face} face registered {len(live)} tools, "
                f"extra={sorted(live - docs[face])[:5]}, missing={sorted(docs[face] - live)[:5]}"
            )
            assert m.face == face

        os.environ.pop(public_face.FACE_ENV, None)
        default_mcp = importlib.reload(server_module).mcp
        assert default_mcp.face == "consumer"
        assert set(registered_tool_names(default_mcp)) == docs["consumer"]

        retired = {"crawl_tasks", "crawl_task", "source_probe", "source_request",
                   "data_flow_create", "data_flow_get", "data_stats", "hotel_kpi"}
        assert not (retired & set(_manifest_tools()))
        for face_decl in docs.values():
            assert not (retired & face_decl)

        os.environ[public_face.FACE_ENV] = "full"
        try:
            importlib.reload(server_module)
        except public_face.FaceConfigError:
            pass
        else:
            raise AssertionError("full face must be rejected at import")
    finally:
        if original is None:
            os.environ.pop(public_face.FACE_ENV, None)
        else:
            os.environ[public_face.FACE_ENV] = original
        importlib.reload(server_module)

    assert public_face.resolve_face("ops") == "ops"