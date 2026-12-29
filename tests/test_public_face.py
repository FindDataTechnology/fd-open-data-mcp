"""Public face selection (openspec: public-read-surface).

Four honesty rules, each with the failure it prevents:

1. Declared-but-not-registered fails at startup (a shrunken face nobody notices
   is the `-32004 cold start` shape: the copilot answers nothing and no one can
   tell why).
2. An empty declaration means zero tools, never "no filtering = everything".
3. An unset face defaults to `consumer` (8 tools), never the full registry.
4. Tools outside the active face are skipped at registration time — a consumer
   process never builds the management/local tools, and the live provider only
   holds the declared face.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fd_open_data_mcp import public_face
from fd_open_data_mcp.public_face import (
    FaceConfigError,
    FaceScopedFastMCP,
    apply_face,
    declared_tool_names,
    load_public_declaration,
    registered_tool_names,
    resolve_face,
)


@pytest.fixture()
def mcp():
    """A fresh server instance, unmodified by any other test's face work.

    Reloads on teardown too, so later test modules importing ``server.mcp`` do
    not inherit a face-trimmed registry.
    """
    import importlib

    from fd_open_data_mcp import server as server_module

    importlib.reload(server_module)
    yield server_module.mcp
    importlib.reload(server_module)


def test_registration_is_face_scoped_at_decoration_time(mcp):
    """The consumer process registers only its 8 tools; skipped names never enter FastMCP."""
    assert isinstance(mcp, FaceScopedFastMCP)
    assert mcp.face == "consumer"
    names = registered_tool_names(mcp)
    assert len(names) == 8
    assert len(mcp.skipped_tool_names) > 0
    assert mcp.skipped_tool_names == ("crawl_run_task",)
    assert "crawl_tasks" not in mcp.skipped_tool_names
    assert "crawl_run_task" in mcp.skipped_tool_names
    assert not (set(mcp.skipped_tool_names) & set(names))


def test_server_module_decorates_only_live_consumer_tools():
    """server.py 里只允许六个 live 读工具保留 @mcp.tool 装饰器。

    管理/控制面函数留在模块里也只是普通 Python 函数；不再以 MCP 工具形态声明，
    也不参与 FaceScopedFastMCP 的启动注册。
    """
    import ast
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1]
           / "fd_open_data_mcp" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    decorated = {
        node.name
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.decorator_list
    }
    assert decorated == {"read", "capabilities", "discover", "unified_list", "get", "coverage"}


def test_control_modules_have_no_mcp_registrars_or_decorators():
    """控制面/垂类模块只提供普通 Python handler，不再有 register_*_tools 闭包。"""
    import ast
    from pathlib import Path
    from fd_open_data_mcp.control_plane import CONTROL_HANDLER_MODULES, CONTROL_HANDLERS

    root = Path(__file__).resolve().parents[1]
    for module_name in CONTROL_HANDLER_MODULES:
        path = root / (module_name.replace(".", "/") + ".py")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        functions = [
            n for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        assert not any(n.name.startswith("register_") for n in functions), module_name
        assert not any(n.decorator_list for n in functions), module_name
    for name in ("policy_delete", "platform_trigger", "source_request",
                 "dataset_query", "hotel_universe", "restaurant_universe",
                 "flower_trade"):
        assert name in CONTROL_HANDLERS, name
    assert len(CONTROL_HANDLERS) >= 58


def test_default_consumer_face_registers_eight_tools(mcp):
    kept = registered_tool_names(mcp)
    assert len(kept) == 8
    assert set(kept) == {
        "capabilities", "discover", "list", "get", "read", "coverage",
        "crawl_request", "crawl_request_status",
    }
    # Startup verification still passes against the live provider.
    assert set(apply_face(mcp, "consumer")) == set(kept)
    assert registered_tool_names(mcp) == sorted(kept)


@pytest.fixture()
def load_face(monkeypatch):
    """Reload the server under a face and restore the default on teardown."""
    import importlib
    import os

    from fd_open_data_mcp import server as server_module

    def _load(face: str):
        monkeypatch.setenv(public_face.FACE_ENV, face)
        return importlib.reload(server_module).mcp

    yield _load
    monkeypatch.delenv(public_face.FACE_ENV, raising=False)
    os.environ.pop(public_face.FACE_ENV, None)
    importlib.reload(server_module)


def test_face_config_rejects_full(mcp):
    with pytest.raises(FaceConfigError):
        apply_face(mcp, "full")


def test_public_face_registers_exactly_the_declaration(load_face):
    declared = declared_tool_names(load_public_declaration())
    public_mcp = load_face("public")
    assert registered_tool_names(public_mcp) == sorted(declared)
    assert len(declared) == 6


def test_public_face_keeps_no_write_or_ops_tools(load_face):
    """The curation rule itself: nothing that writes, crawls, or reads ops."""
    kept = set(registered_tool_names(load_face("public")))
    assert "crawl_request" not in kept
    forbidden_prefixes = (
        "policy_", "platform_", "scope_", "auth_",
        "add_", "update_", "register_", "import_", "record_", "seed_",
        "confirm_", "review_", "propose_", "run_", "plan_", "generate_",
    )
    leaked = sorted(n for n in kept if n.startswith(forbidden_prefixes))
    assert not leaked, f"write/ops tools leaked into the public face: {leaked}"
    for exact in ("fetch", "rank_sources", "crawl_status", "coverage_report", "ai_search", "crawl_request"):
        assert exact not in kept, f"{exact} must never reach visitors"


def test_empty_declaration_means_zero_tools():
    from fastmcp import FastMCP

    raw = FastMCP(name="empty-face-test")

    @raw.tool
    def list() -> dict:
        return {}

    empty = {"schema": "mcp-tool-surface/v1", "tools": []}
    kept = apply_face(raw, "public", declaration=empty)
    assert kept == []
    assert registered_tool_names(raw) == [], "an empty declaration must not fall back to 'everything'"


def test_ghost_declaration_fails_loudly():
    from fastmcp import FastMCP

    raw = FastMCP(name="ghost-face-test")

    @raw.tool
    def list() -> dict:
        return {}

    ghost = {
        "schema": "mcp-tool-surface/v1",
        "tools": [{"name": "list", "why": "real"}, {"name": "no_such_tool", "why": "ghost"}],
    }
    with pytest.raises(FaceConfigError) as exc:
        apply_face(raw, "public", declaration=ghost)
    assert "no_such_tool" in str(exc.value)


def test_declaration_entry_needs_a_reason(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(json.dumps({"schema": "mcp-tool-surface/v1", "tools": [{"name": "read"}]}))
    with pytest.raises(FaceConfigError) as exc:
        load_public_declaration(path)
    assert "why" in str(exc.value)


def test_declaration_rejects_duplicates(tmp_path):
    path = tmp_path / "d.json"
    path.write_text(
        json.dumps(
            {
                "schema": "mcp-tool-surface/v1",
                "tools": [
                    {"name": "read", "why": "a"},
                    {"name": "read", "why": "b"},
                ],
            }
        )
    )
    with pytest.raises(FaceConfigError) as exc:
        load_public_declaration(path)
    assert "twice" in str(exc.value)


def test_consumer_face_registers_exactly_the_commercial_set(mcp):
    kept = set(registered_tool_names(mcp))
    doc = load_public_declaration(public_face.DEFAULT_CONSUMER_DECLARATION)
    assert kept == set(declared_tool_names(doc))
    # Six unified reads + built-in cloud crawl request survive; everything else does not.
    assert {"capabilities", "discover", "list", "get", "read", "coverage"} <= kept
    assert {"crawl_request", "crawl_request_status"} <= kept
    for gone in (
        "read_series", "list_concepts", "data_stats", "hotel_kpi",
        "import_catalog", "plan_crawl", "auth_status", "scope_create", "policy_create",
        "data_flow_create", "crawl_tasks", "source_request", "crawl_run_task",
    ):
        assert gone not in kept


def test_consumer_surface_equals_the_manifest_commercial_set(mcp):
    """The consumer declaration must track every commercial tool.

    Consumer deployments ship only this file. A tool promoted to commercial in
    tool-surface.json that is missing here is silently dropped from the running
    face — exactly how the 36-tool whitelist hid the whole data-flow surface
    from the data-flow-steward pack.
    """
    root = Path(__file__).resolve().parents[1]
    manifest = json.loads((root / "tool-surface.json").read_text(encoding="utf-8"))
    commercial = set(manifest["rules"]["commercial_tools"])
    declared = set(
        declared_tool_names(load_public_declaration(public_face.DEFAULT_CONSUMER_DECLARATION))
    )
    assert declared == commercial
    # Every consumer tool carries behavior hints (selfcheck arm 丙, checked here
    # against the runtime annotation table the tools actually register with).
    from fd_open_data_mcp.annotations import TOOL_ANNOTATIONS

    assert declared <= set(TOOL_ANNOTATIONS)
    # The commercial count must equal the declared budget: adding a commercial
    # tool without a visible budget bump fails here.
    assert len(declared) == manifest["max_consumer_tools"] == 8
    assert "coverage" in declared and "crawl_request_status" in declared
    kept = set(registered_tool_names(mcp))
    assert kept == commercial
    assert {
        "capabilities", "discover", "list", "get", "read", "coverage",
        "crawl_request", "crawl_request_status",
    } == kept


def test_consumer_face_does_not_narrow_data():
    # Data narrowing is a public-face rule; commercial agents read the full store.
    public_face.set_active_face("consumer")
    try:
        public_face.assert_concept_visible(session=None, concept_id=1)
    finally:
        public_face.set_active_face("consumer")


def test_unknown_face_refuses_startup():
    with pytest.raises(FaceConfigError) as exc:
        resolve_face("bogus")
    msg = str(exc.value)
    assert "bogus" in msg and "consumer" in msg and "public" in msg and "local" in msg


def test_unset_face_is_consumer(monkeypatch):
    monkeypatch.delenv(public_face.FACE_ENV, raising=False)
    assert resolve_face() == "consumer"
    monkeypatch.setenv(public_face.FACE_ENV, "  ")
    assert resolve_face() == "consumer"


# ── Data-range narrowing (spec: 只读不等于可公开) ────────────────────────────

class _Row:
    def __init__(self, verified, deprecated):
        self.verified = verified
        self.deprecated = deprecated


class _Session:
    """Minimal stand-in for the ORM session: get(Concept, id) by id."""

    def __init__(self, rows):
        self._rows = rows

    def get(self, _model, key):
        return self._rows.get(key)


def test_public_face_refuses_unverified_concept():
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("public")
    try:
        session = _Session({1: _Row(verified=False, deprecated=False)})
        with pytest.raises(PermissionError) as exc:
            pf.assert_concept_visible(session, 1)
        assert "verified" in str(exc.value)
    finally:
        pf.set_active_face("consumer")


def test_public_face_refuses_deprecated_concept():
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("public")
    try:
        session = _Session({2: _Row(verified=True, deprecated=True)})
        with pytest.raises(PermissionError):
            pf.assert_concept_visible(session, 2)
    finally:
        pf.set_active_face("consumer")


def test_public_face_refuses_unknown_id():
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("public")
    try:
        with pytest.raises(PermissionError) as exc:
            pf.assert_concept_visible(_Session({}), 999)
        assert "unknown id" in str(exc.value)
    finally:
        pf.set_active_face("consumer")


def test_public_face_admits_verified_concept():
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("public")
    try:
        pf.assert_concept_visible(_Session({3: _Row(verified=True, deprecated=False)}), 3)
    finally:
        pf.set_active_face("consumer")


def test_consumer_face_does_not_narrow_verified_flag():
    """The guard is inert off the public face — existing behavior byte-for-byte."""
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("consumer")
    session = _Session({1: _Row(verified=False, deprecated=True)})
    pf.assert_concept_visible(session, 1)  # must not raise
    pf.assert_concept_visible(_Session({}), 999)  # unknown id also fine


def test_registry_only_indicator_by_code_is_admitted():
    """Registry indicators have no local row; their gate is the registry itself."""
    from fd_open_data_mcp import public_face as pf

    pf.set_active_face("public")
    try:
        pf.assert_concept_visible(_Session({}), "SPY_ma5")  # non-numeric → admitted
    finally:
        pf.set_active_face("consumer")


def test_declaration_ships_inside_the_package():
    """The wheel is what runs in production; a path outside the package is absent there.

    This repo has already paid for this lesson once (price_sources/declarations.yaml
    was undeclared and the wheel shipped 0 yaml files). The failure mode here is a
    public face that refuses to start — intended, but discovered late.
    """
    from pathlib import Path

    import fd_open_data_mcp

    pkg_dir = Path(fd_open_data_mcp.__file__).resolve().parent
    decl = pkg_dir / "tool-surface.public.json"
    assert decl.is_file(), f"declaration must live inside the package: {decl}"
    # And the shipped default must point at exactly that file.
    from fd_open_data_mcp.public_face import DEFAULT_DECLARATION

    assert DEFAULT_DECLARATION.resolve() == decl.resolve()
