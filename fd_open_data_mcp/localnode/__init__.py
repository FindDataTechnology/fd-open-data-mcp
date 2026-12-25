"""Local node runtime (ai-native-substrate W3).

The local node is the machine a DAAS user runs. In the FACET work model it is
an *executor node*: FACET owns scheduling/leases/ledger, the node owns the
actual crawl work. This package keeps the node's own shared pieces:

- :mod:`fd_open_data_mcp.localnode.schedule` — UTC cron in, human text out
  (UTC + local time always shown together).
- :mod:`fd_open_data_mcp.localnode.runner` — deterministic executor for the
  owner's ``CrawlTask`` rows (due detection + run ledger).
- :mod:`fd_open_data_mcp.localnode.workcard` — render a recurring crawl task
  as a FACET ``run-card/1`` so a tick loop (facet work / cron / launchd) can
  drive it without a single LLM session.
- :mod:`fd_open_data_mcp.localnode.node` — node root layout (``node.json``).
"""
from __future__ import annotations

from fd_open_data_mcp.localnode.schedule import (
    CADENCE_ALIASES,
    cadence_with_tz,
    humanize_cron,
    next_run,
    normalize_cadence,
    parse_cron,
    schedule_view,
)
from fd_open_data_mcp.localnode.runner import (
    append_run_record,
    due_state,
    list_due_tasks,
    node_root,
    read_run_records,
    run_due,
    run_task_local,
    runs_ledger_path,
)

__all__ = [
    "CADENCE_ALIASES",
    "append_run_record",
    "cadence_with_tz",
    "due_state",
    "humanize_cron",
    "list_due_tasks",
    "next_run",
    "node_root",
    "normalize_cadence",
    "parse_cron",
    "read_run_records",
    "run_due",
    "run_task_local",
    "runs_ledger_path",
    "schedule_view",
]