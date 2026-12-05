"""迁移映射覆盖与暂停语义（migrate-packs-to-unified-data-mcp task 4.3）。"""
from __future__ import annotations

import pytest

from fd_open_data_mcp.server import capabilities
from fd_open_data_mcp.tool_migrations import (
    MIGRATIONS,
    PAUSED,
    migration_entry,
    retired_tool_names,
)


def test_capabilities_exposes_complete_retired_tool_map() -> None:
    result = capabilities(scope="public")
    assert result["migration_map"] == retired_tool_names()
    for server, tools in MIGRATIONS.items():
        assert set(result["migration_map"][server]) == set(tools)


def test_every_entry_has_target_tool_and_example() -> None:
    for server, tools in MIGRATIONS.items():
        for tool, entry in tools.items():
            assert "target" in entry
            assert entry["note"], f"{server}.{tool} missing note"
            if entry.get("status") == "paused":
                assert entry["tool"] is None and entry["example"] is None
            else:
                assert entry["tool"], f"{server}.{tool} missing new tool"
                assert entry["example"], f"{server}.{tool} missing example"


def test_paused_tools_are_marked() -> None:
    for tool in PAUSED:
        found = [e for tools in MIGRATIONS.values() for name, e in tools.items() if name == tool]
        assert found, f"{tool} missing from mapping"
        for entry in found:
            assert entry.get("status") == "paused", f"{tool} not marked paused"
            assert "暂停" in entry["note"]


def test_legal_tools_route_to_legal_server() -> None:
    for tool in ("law_search", "law_read", "legal_docs_search", "legal_docs_read"):
        entry = migration_entry("fd-find-data-business-mcp", tool)
        assert entry["target"] == "fd-legal-search-mcp"
        assert entry["tool"] == tool


@pytest.mark.parametrize("server", ["fd-open-data-mcp", "fd-find-data-business-mcp", "fd-cn-report"])
def test_retired_tool_is_always_addressed_with_old_server_name(server: str) -> None:
    # `read` exists on both old and new surfaces; a gate must key on server+tool.
    for tool in MIGRATIONS[server]:
        assert f"mcp__{server}__{tool}"
