"""Tool `limit` is a hard cap, not a default (fix-open-data-limit-cap).

A caller passing an enormous limit must be clamped, never allowed to pull the
whole table/index into one MCP response.
"""
from __future__ import annotations

import fd_open_data_mcp.entity_graph_tools as eg
from fd_open_data_mcp import server


def test_clamp_helper_bounds_and_floors():
    assert server._clamp_tool_limit(10_000_000, 20, 200) == 200
    assert server._clamp_tool_limit(0, 20, 200) == 1
    assert server._clamp_tool_limit(-5, 20, 200) == 1
    assert server._clamp_tool_limit(3, 20, 200) == 3


def test_list_entities_clamps_limit_to_max(monkeypatch):
    seen: list[int] = []

    def fake_list(entity_type, cap, offset):
        seen.append(cap)
        return [{"code": "X"}]

    monkeypatch.setattr(eg, "list_entities", fake_list)
    monkeypatch.setattr(eg, "count_entities", lambda et: 10_000_000)

    out = server.list_entities("stock", limit=10_000_000)
    assert seen[-1] == server.LIST_ENTITIES_MAX_ROWS
    assert "truncated" in out

    server.list_entities("stock", limit=0)
    assert seen[-1] == 1
    server.list_entities("stock", limit=-7)
    assert seen[-1] == 1
    server.list_entities("stock", limit=3)
    assert seen[-1] == 3


def test_semantic_search_clamps_limit(monkeypatch):
    seen: list[int] = []

    def fake_search(query, entity_type, frequency, limit):
        seen.append(limit)
        return []

    monkeypatch.setattr(
        "fd_open_data_mcp.semantic_search.semantic_search", fake_search)
    monkeypatch.setattr(
        "fd_open_data_mcp.semantic.registry_search.search_registry",
        lambda q, n: [])

    out = server.semantic_search("unique-limit-cap-query", limit=10_000_000)
    assert seen and seen[0] == server.MAX_SEARCH_RESULTS
    assert out["count"] == 0


def test_scoped_backfill_fetches_past_out_of_scope_head():
    """A scoped search must not stop at a top-K filled by out-of-scope hits."""
    resolved = {"rules": {"source_dbs": ["in-scope"], "domains": [],
                          "semantic_codes": [], "native_codes": []}}
    pages = {
        1: [{"source_db": "other"}],
        2: [{"source_db": "other"}, {"source_db": "in-scope"}],
    }
    seen: list[int] = []

    def fetch(n):
        seen.append(n)
        return pages[n]

    assert server._scoped_backfill(fetch, resolved, 1) == [{"source_db": "in-scope"}]
    assert seen == [1, 2]
