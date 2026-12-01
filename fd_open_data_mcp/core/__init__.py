"""Shared data-fetch surface for consumer MCP servers.

This module is the public import target for *reading data*, as opposed to
running the MCP server. Consumer servers (`fd-find-data-business-mcp`,
`fd-cn-report`, `fd-quant`, the DAAS domain tools) import from here instead of
reaching into `fetch.*` / `ai_search` / `server` directly, so there is one
declared seam and a second implementation has somewhere to be rejected.

Stability: the names below are the contract. Reaching into `fetch.dispatch`
or `server` from a consumer is what this module replaces.

`read`, `read_series`, `read_range`, `semantic_search`, `graph_search`,
`resolve_entity`, `list_concepts` still live in `server.py` (they use scope and
public-face state that the server owns). They are resolved lazily so importing
this module does not construct a FastMCP server; the underlying function is the
same object the tool registers, which is what keeps behaviour identical.
"""

from __future__ import annotations

from fd_open_data_mcp import engines
from fd_open_data_mcp.ai_search import ai_search
from fd_open_data_mcp.fetch.cache import read_cache, read_cache_range
from fd_open_data_mcp.fetch.dispatch import read as dispatch_read
from fd_open_data_mcp.fetch.dispatch import read_range as dispatch_read_range

#: Resolved from ``server`` on first access (server-owned scope / face state).
_LAZY_SERVER_EXPORTS = frozenset({
    "read",
    "read_series",
    "read_range",
    "semantic_search",
    "semantic_search_entities",
    "semantic_search_unified",
    "graph_search",
    "resolve_entity",
    "list_concepts",
    "rank_sources",
})

__all__ = [
    "engines",
    "ai_search",
    "read_cache",
    "read_cache_range",
    "dispatch_read",
    "dispatch_read_range",
    *_LAZY_SERVER_EXPORTS,
]


def __getattr__(name: str):
    if name in _LAZY_SERVER_EXPORTS:
        from fd_open_data_mcp import server

        return getattr(server, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
