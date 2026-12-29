"""MCP server tests: tool registration + a couple invocations."""
import asyncio
from pathlib import Path

import pytest

from fd_open_data_mcp.server import mcp


def test_tools_registered():
    tools = asyncio.run(mcp.list_tools())
    names = {t.name for t in tools}
    expected = {
        "capabilities", "discover", "list", "get", "read", "coverage",
        "crawl_request", "crawl_request_status",
    }
    assert names == expected
    # Retired compatibility tools are no longer registered on any face.
    for gone in ("import_catalog", "list_concepts", "data_stats", "crawl_tasks", "data_flow_create"):
        assert gone not in names


def test_list_concepts_tool(session):
    from fd_open_data_mcp.server import list_concepts
    assert isinstance(list_concepts(), list)


def test_list_concept_families_tool(session):
    from fd_open_data_mcp.server import list_concept_families
    assert isinstance(list_concept_families(), list)


def _akshare_registry_present() -> bool:
    from fd_open_data_mcp.catalog.providers import PROVIDERS
    return Path(PROVIDERS["akshare"]["registry_db"]()).exists()


@pytest.mark.skipif(not _akshare_registry_present(),
                    reason="fd-akshare registry.db not in this workspace (package retired)")
def test_import_catalog_tool(session):
    from fd_open_data_mcp.server import import_catalog
    r = import_catalog("akshare")
    assert r["provider"] == "akshare" and r["curated_count"] > 0
