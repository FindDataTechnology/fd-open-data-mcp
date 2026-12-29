"""Tool behavior annotations contract (mcp-tool-annotations).

The table covers exactly the 9 live MCP tools (consumer 8 + local 1):

1. **Completeness** — every tool registered on the active face carries all four
   hints, read from the live provider (consumer face by default = 8 tools).
2. **Coverage of every declared face tool** — the union of the consumer/public/
   local declarations equals the annotation table; control-plane and retired
   handlers have no MCP annotation entry.
3. **Agreement with the implementation** — writing tools are not marked
   read-only, destructive tools are exactly the irreversible deletes (none on
   the live surface), and the open-world / non-idempotent sets are explicit.
"""
from __future__ import annotations

import asyncio

import pytest

from fd_open_data_mcp.annotations import (
    TOOL_ANNOTATIONS,
    annotations_for,
    READ_ONLY,
    WRITE_IDEMPOTENT,
    WRITE_OPEN_WORLD_IDEMPOTENT,
    WRITE_OPEN_WORLD_NOT_IDEMPOTENT,
)
from fd_open_data_mcp.server import mcp

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

LIVE_TOOLS = {
    "capabilities", "discover", "list", "get", "coverage", "read",
    "crawl_request", "crawl_request_status", "crawl_run_task",
}

EXPECTED = {
    "capabilities": READ_ONLY,
    "discover": WRITE_IDEMPOTENT,
    "list": READ_ONLY,
    "get": READ_ONLY,
    "coverage": READ_ONLY,
    "read": WRITE_OPEN_WORLD_IDEMPOTENT,
    "crawl_request": WRITE_OPEN_WORLD_NOT_IDEMPOTENT,
    "crawl_request_status": READ_ONLY,
    "crawl_run_task": WRITE_OPEN_WORLD_NOT_IDEMPOTENT,
}

#: Live tools that write persistent state (hit counters, read-through cache,
#: crawl execution rows).
WRITES_STATE = {"discover", "read", "crawl_request", "crawl_run_task"}
OPEN_WORLD = {"read", "crawl_request", "crawl_run_task"}
NOT_IDEMPOTENT = {"crawl_request", "crawl_run_task"}
DESTRUCTIVE: set[str] = set()


@pytest.fixture(scope="module")
def runtime() -> dict[str, dict]:
    """The four hints exactly as ``tools/list`` reports them."""
    out: dict[str, dict] = {}
    for t in asyncio.run(mcp.list_tools()):
        a = t.annotations
        assert a is not None, f"{t.name} declares no behavior annotations"
        out[t.name] = {k: getattr(a, k) for k in HINTS}
    return out


def test_annotation_table_is_exactly_the_live_surface():
    assert set(TOOL_ANNOTATIONS) == LIVE_TOOLS
    for name, expected in EXPECTED.items():
        assert TOOL_ANNOTATIONS[name] == expected, name


def test_every_registered_tool_declares_all_four_hints(runtime):
    assert runtime, "runtime registry is empty"
    for name, a in runtime.items():
        for k in HINTS:
            assert a[k] is not None, f"{name}.{k} is not declared"


def test_runtime_registry_matches_annotation_table(runtime):
    missing = set(runtime) - set(TOOL_ANNOTATIONS)
    assert not missing, f"runtime tools missing from TOOL_ANNOTATIONS: {sorted(missing)}"
    for name, hints in runtime.items():
        assert hints == TOOL_ANNOTATIONS[name], name


def test_declared_face_tools_equal_the_annotation_table():
    from fd_open_data_mcp import public_face

    declared: set[str] = set()
    for path in (
        public_face.DEFAULT_CONSUMER_DECLARATION,
        public_face.DEFAULT_DECLARATION,
        public_face.DEFAULT_LOCAL_DECLARATION,
    ):
        declared |= set(public_face.declared_tool_names(public_face.load_public_declaration(path)))
    assert declared == set(TOOL_ANNOTATIONS) == LIVE_TOOLS


def test_unknown_tool_raises_instead_of_defaulting():
    with pytest.raises(KeyError):
        annotations_for("no_such_tool")


def test_writing_tools_are_not_marked_read_only():
    for name in WRITES_STATE:
        assert name in TOOL_ANNOTATIONS
        assert TOOL_ANNOTATIONS[name]["readOnlyHint"] is False, name


def test_readers_are_read_only_and_idempotent():
    readers = set(TOOL_ANNOTATIONS) - WRITES_STATE
    assert readers
    for name in readers:
        assert TOOL_ANNOTATIONS[name]["readOnlyHint"] is True, name
        assert TOOL_ANNOTATIONS[name]["idempotentHint"] is True, name


def test_destructive_matches_the_delete_tools():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if a["destructiveHint"]}
    assert marked == DESTRUCTIVE


def test_open_world_matches_live_external_content():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if a["openWorldHint"]}
    assert marked == OPEN_WORLD


def test_non_idempotent_matches_the_append_and_reject_tools():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if not a["idempotentHint"]}
    assert marked == NOT_IDEMPOTENT


def test_no_writing_tool_is_both_read_only_and_destructive():
    for name, a in TOOL_ANNOTATIONS.items():
        assert not (a["readOnlyHint"] and a["destructiveHint"]), name


def test_annotations_are_per_tool_copies():
    a = annotations_for("crawl_request")
    a["readOnlyHint"] = True
    assert annotations_for("crawl_request")["readOnlyHint"] is False