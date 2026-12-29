"""Crawl-visibility internal handler (add-crawl-visibility).

``crawl_status`` is a plain Python function — the on-demand pull channel that
complements the push notifications (scan/digest); it is not an MCP tool. It
returns the same datasource-centric snapshot the daily digest produces (both
call ``snapshot.build_snapshot``). Read-only: operates through the same session
factory as the other control-plane handlers and mutates nothing.
"""
from __future__ import annotations

from sqlalchemy.orm import Session

from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.visibility import snapshot


def _session() -> Session:
    return get_database().get_session()

def crawl_status(
    hours: int = 24,
    run_limit: int = 20,
) -> dict:
    """Return a structured snapshot of crawl state (on-demand visibility).

    Answers "what is the scraw doing / what will it crawl" without a manual
    DB query. Datasource-centric, matching the daily digest. Read-only.

    Args:
        hours: Window for per-source fetch outcome counts (default 24).
        run_limit: How many recent policy_runs to return (default 20).

    Returns:
        ``{recent_runs, running_runs, fleet, stale_runs,
        per_source_outcome, circuit_state, next_runs, today_scheduled,
        summary}`` — recent runs with status + target datasources;
        currently open runs with live yield counters; fleet health
        (enabled, reachable, open-runs vs capacity); stale runs (>90 min
        in 'running'); per-``real_source`` ok/error over the window;
        circuit state; ``next_runs`` — each enabled policy's next cron
        fire in its own timezone, nearest first (the forward-looking
        schedule section; ``today_scheduled`` remains for the daily
        digest); and a roll-up ``summary``.
    """
    s = _session()
    try:
        return snapshot.build_snapshot(s, hours=hours, run_limit=run_limit)
    finally:
        s.close()
