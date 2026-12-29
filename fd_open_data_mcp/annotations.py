"""MCP tool behavior annotations (mcp-tool-annotations).

Only the 9 live MCP tools (consumer 8 + local 1) declare the four MCP hints
here. ``register_crawl_intake_tools`` and the six decorators in ``server.py``
read this table through ``annotations_for``; ``tests/test_tool_annotations.py``
compares the table against the runtime registry built for each face. Unknown
names raise ``KeyError`` so a newly added tool cannot silently default.

Control-plane CRUD handlers are ordinary Python functions, not MCP tools, and
therefore have no entry here; their behavior/audit metadata belongs to the
control API + RBAC layer.

Judgment rules:

* ``readOnlyHint`` — False whenever the tool can write a persistent row: the
  scoped search hit counters (``discover``), the read-through fetch cache
  (``read``), and the crawl-request / local-run execution rows.
* ``destructiveHint`` — no live MCP tool deletes or irreversibly overwrites.
* ``idempotentHint`` — True when repeating converges on the same data state;
  False for per-call execution rows (``crawl_request``, ``crawl_run_task``).
* ``openWorldHint`` — True only where returned content comes from a live,
  non-enumerable external source: ``read`` and the crawl execution tools.
"""
from __future__ import annotations

from typing import Any

# ─── flag profiles ──────────────────────────────────────────────────────────

#: Pure read: no persistent write, closed world, retry-safe.
READ_ONLY: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

#: Writes persistent state but converges on re-run (upsert / hit counter).
WRITE_IDEMPOTENT: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

#: Writes an execution record per call and serves live upstream content.
WRITE_OPEN_WORLD_NOT_IDEMPOTENT: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": True,
}

#: Read-through cache / gap fill: writes, converges, serves live content.
WRITE_OPEN_WORLD_IDEMPOTENT: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": True,
}


# ─── the live table (9 tools: consumer 8 + local 1) ─────────────────────────
TOOL_ANNOTATIONS: dict[str, dict[str, Any]] = {
    # ── unified read surface (server.py) ───────────────────────────────────
    "capabilities": dict(READ_ONLY),
    "discover": dict(WRITE_IDEMPOTENT),  # scoped hit counters on ai_search
    "list": dict(READ_ONLY),
    "get": dict(READ_ONLY),
    "coverage": dict(READ_ONLY),
    "read": dict(WRITE_OPEN_WORLD_IDEMPOTENT),  # read-through fetch cache
    # ── self-serve crawl intake (intake_tools.py) ──────────────────────────
    "crawl_request": dict(WRITE_OPEN_WORLD_NOT_IDEMPOTENT),
    "crawl_request_status": dict(READ_ONLY),
    # ── local node execution (intake_tools.py, local face) ─────────────────
    "crawl_run_task": dict(WRITE_OPEN_WORLD_NOT_IDEMPOTENT),
}


def annotations_for(name: str) -> dict[str, Any]:
    """The four hints for ``name`` as a fresh copy.

    An unknown name raises ``KeyError``: a silent default would let a tool that
    forgot its declaration pass the runtime contract test.
    """
    try:
        return dict(TOOL_ANNOTATIONS[name])
    except KeyError:
        raise KeyError(
            f"tool {name!r} has no entry in annotations.TOOL_ANNOTATIONS"
        ) from None