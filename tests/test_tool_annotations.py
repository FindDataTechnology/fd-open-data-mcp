"""Tool behavior annotations contract (mcp-tool-annotations).

Three things must hold, or a client's auto-approval policy is built on sand:

1. **Completeness** — every tool registered on the active face carries all four
   hints. The runtime registry is read from the live provider (consumer face by
   default = 8 tools), never by counting decorators.
2. **Coverage of every declared face tool** — all 9 live tools in the
   consumer/public/local declarations have entries in ``TOOL_ANNOTATIONS``, and
   the runtime surface is a subset of the table. Internal/control-plane and
   retired compatibility names remain in the table only because skipped
   ``@mcp.tool`` expressions and internal readers still reference them; they are
   never registered on any face.
3. **Agreement with the implementation** — no tool that writes persistent
   state may be marked read-only. The expected-write set below is written by
   hand from reading the implementations, so changing a tool's side effects
   without updating its declaration turns this file red.
"""
from __future__ import annotations

import asyncio

import pytest

from fd_open_data_mcp.annotations import TOOL_ANNOTATIONS, annotations_for
from fd_open_data_mcp.server import mcp

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

#: Tools that write persistent state (a DB row, a config row, an execution or
#: event row, or the per-(scope, day) hit counters). This is the EXPECTED set,
#: derived by reading each implementation — not from the annotation table.
WRITES_STATE = {
    # catalog / semantic ingestion
    "import_catalog", "register_datasource", "register_discovered",
    "enumerate_wbgapi_indicators", "consume_concepts", "propose_bindings",
    "import_crosswalks", "record_concept_mapping", "confirm_binding",
    "update_entity", "update_concept", "update_binding",
    # entity identity / graph
    "seed_entity_identifiers", "add_entity_identifier", "add_entity",
    "add_relationship",
    # search: scoped variants record a per-(scope, day) hit counter
    "semantic_search", "semantic_search_unified", "ai_search", "discover",
    "list_registry_entries", "re_embed_concept",
    # ranking / planning lazily seed source_rankings rows
    "rank_sources", "plan_crawl", "policy_estimate",
    # retrieval scopes
    "scope_create", "scope_update", "scope_delete", "scope_bind_caller",
    "scope_unbind_caller",
    # concept-fetch: read-through cache writes, gap fill, forced refresh
    "read", "read_series", "fetch", "price_series",
    # scheduled refresh
    "generate_refresh_schedules", "run_schedule",
    # crawl policy
    "policy_create", "policy_update", "policy_enable", "policy_disable",
    "policy_delete", "policy_trigger_now",
    # crawl platform
    "platform_trigger", "platform_cancel_run", "platform_cancel_pending",
    # self-serve crawl-intake: submit inserts a task row
    "crawl_request",
    # self-serve crawler (W3): probe ledger line + CrawlTask row, both live-page
    "source_probe", "source_request",
    # W3.5 local node: runs one own CrawlTask (status/rows + runs.jsonl line)
    "crawl_run_task",
    # W4 conventions: appends a convention line (idempotent on identical replay)
    "convention_record",
    # data-flow steward: create/update/toggle write flow rows; notify pushes
    "data_flow_create", "data_flow_update", "notify",
    # identity pool: status applies the station timeout backstop
    "auth_status", "auth_request_login", "auth_launch_login",
    # source-discovery pipeline: discovery/candidate/analysis rows, manifest
    # drafts, and draft approve/reject transitions
    "source_discovery_record", "source_analysis_save", "source_manifest_save",
    "source_manifest_decide",
}

#: Tools that can delete or irreversibly overwrite what a caller cannot recover.
DESTRUCTIVE = {"scope_delete", "policy_delete"}

#: Tools whose content comes from a live, non-enumerable external source.
OPEN_WORLD = {
    "read", "read_series", "fetch", "run_schedule", "enumerate_wbgapi_indicators",
    "price_series",
    "crawl_request", "source_probe", "source_request", "crawl_run_task",
}

#: Tools that append a new row per call (or reject the second call), so a
#: replay is not a no-op even though the first call's state change persists.
NOT_IDEMPOTENT = {
    "add_entity", "add_relationship", "scope_create", "scope_unbind_caller",
    "scope_delete", "policy_delete", "fetch", "run_schedule", "policy_create",
    "policy_trigger_now", "platform_trigger", "platform_cancel_run",
    "platform_cancel_pending", "auth_request_login", "auth_launch_login",
    "crawl_request", "source_probe", "source_request", "crawl_run_task",
    "data_flow_create", "notify",
    "source_discovery_record", "source_analysis_save", "source_manifest_save",
    "source_manifest_decide",
}


@pytest.fixture(scope="module")
def runtime() -> dict[str, dict]:
    """The four hints exactly as ``tools/list`` reports them."""
    out: dict[str, dict] = {}
    for t in asyncio.run(mcp.list_tools()):
        a = t.annotations
        assert a is not None, f"{t.name} declares no behavior annotations"
        out[t.name] = {k: getattr(a, k) for k in HINTS}
    return out


def test_every_registered_tool_declares_all_four_hints(runtime):
    assert runtime, "runtime registry is empty"
    for name, a in runtime.items():
        for k in HINTS:
            assert a[k] is not None, f"{name}.{k} is not declared"


def test_runtime_registry_is_covered_by_annotation_table(runtime):
    missing = set(runtime) - set(TOOL_ANNOTATIONS)
    assert not missing, f"runtime tools missing from TOOL_ANNOTATIONS: {sorted(missing)}"


def test_every_declared_face_tool_has_annotations():
    from fd_open_data_mcp import public_face

    declared: set[str] = set()
    for path in (
        public_face.DEFAULT_CONSUMER_DECLARATION,
        public_face.DEFAULT_DECLARATION,
        public_face.DEFAULT_LOCAL_DECLARATION,
    ):
        declared |= set(public_face.declared_tool_names(public_face.load_public_declaration(path)))
    missing = declared - set(TOOL_ANNOTATIONS)
    assert not missing, f"declared face tools missing annotations: {sorted(missing)}"
    assert len(declared) == 9


def test_unknown_tool_raises_instead_of_defaulting():
    with pytest.raises(KeyError):
        annotations_for("no_such_tool")


def test_writing_tools_are_not_marked_read_only():
    for name in WRITES_STATE:
        assert name in TOOL_ANNOTATIONS, f"{name} is in the expected-write set but has no annotation"
        assert TOOL_ANNOTATIONS[name]["readOnlyHint"] is False, (
            f"{name} writes persistent state but is marked read-only — "
            "a client would auto-approve it"
        )


def test_readers_are_read_only_and_idempotent():
    readers = set(TOOL_ANNOTATIONS) - WRITES_STATE
    assert readers, "the read-only family is empty — WRITES_STATE overreaches"
    for name in readers:
        assert TOOL_ANNOTATIONS[name]["readOnlyHint"] is True, f"{name} reads but is not marked read-only"
        assert TOOL_ANNOTATIONS[name]["idempotentHint"] is True, f"{name} reads but is not marked idempotent"


def test_destructive_matches_the_delete_tools():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if a["destructiveHint"]}
    assert marked == DESTRUCTIVE, (
        "destructiveHint must mark exactly the delete tools — "
        f"marked: {sorted(marked)}, expected: {sorted(DESTRUCTIVE)}"
    )


def test_open_world_matches_live_external_content():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if a["openWorldHint"]}
    assert marked == OPEN_WORLD, (
        "openWorldHint must mark exactly the tools serving live external "
        f"content — marked: {sorted(marked)}, expected: {sorted(OPEN_WORLD)}"
    )


def test_non_idempotent_matches_the_append_and_reject_tools():
    marked = {n for n, a in TOOL_ANNOTATIONS.items() if not a["idempotentHint"]}
    assert marked == NOT_IDEMPOTENT, (
        "non-idempotent tools must be exactly the append/reject family — "
        f"marked: {sorted(marked)}, expected: {sorted(NOT_IDEMPOTENT)}"
    )


def test_no_writing_tool_is_both_read_only_and_destructive():
    """The two flags contradict each other; the table must never say both."""
    for name, a in TOOL_ANNOTATIONS.items():
        assert not (a["readOnlyHint"] and a["destructiveHint"]), name


def test_annotations_are_per_tool_copies():
    """Mutating one tool's flags must not leak into another's."""
    a = annotations_for("scope_delete")
    a["readOnlyHint"] = True
    assert annotations_for("scope_create")["readOnlyHint"] is False
    assert annotations_for("scope_delete")["readOnlyHint"] is False
