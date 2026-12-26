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
    # 硬顶是 1000（显式提高可被满足，但也不会一次拉全表）；默认仍是 50。
    assert seen[-1] == 1000
    assert "truncated" in out

    server.list_entities("stock", limit=0)
    assert seen[-1] == 1
    server.list_entities("stock", limit=-7)
    assert seen[-1] == 1
    server.list_entities("stock", limit=3)
    assert seen[-1] == 3


def test_semantic_search_clamps_limit(monkeypatch, session):
    """``session`` isolates the scope/cache lookup from CI's global PG DSN."""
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

    assert server._scoped_backfill(fetch, resolved, 1) == (
        [{"source_db": "in-scope"}], False)
    assert seen == [1, 2]


def test_scoped_backfill_cap_is_reported_not_silent():
    """When the whole 2000-row window is out of scope, say capped — not empty."""
    resolved = {"rules": {"source_dbs": ["in-scope"], "domains": [],
                          "semantic_codes": [], "native_codes": []}}

    def fetch(n):
        return [{"source_db": "other"}] * n

    rows, capped = server._scoped_backfill(fetch, resolved, 1)
    assert rows == []
    assert capped is True


def test_cnreport_rules_limit_is_capped(tmp_path):
    import sqlite3

    from fd_open_data_mcp.catalog.cnreport_rules import read_cnreport_rules

    db = tmp_path / "rules.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE script_rules (indicator TEXT)")
    conn.executemany("INSERT INTO script_rules VALUES (?)",
                     [("x",)] * 1200)
    conn.commit()
    conn.close()

    rules, errors = read_cnreport_rules(
        str(db), kind="script", limit=10_000_000)
    assert errors == []
    assert len(rules) == 1000

    # LIMIT -1 would mean "no limit" in SQLite; it must clamp too.
    rules, _ = read_cnreport_rules(str(db), kind="script", limit=-1)
    assert len(rules) == 1
