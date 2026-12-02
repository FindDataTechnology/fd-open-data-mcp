"""Data-flow reconciler: cadence due-check + tick (data-flow-steward 5.1)."""
from __future__ import annotations

import datetime as dt

from fd_open_data_mcp.dataflow import create_data_flow, update_data_flow
from fd_open_data_mcp.dataflow_reconcile import is_due, reconcile_once, default_existing_reader

NOW = dt.datetime(2026, 12, 2, 12, 0, tzinfo=dt.timezone.utc)


class _F:
    def __init__(self, cadence, last):
        self.cadence = cadence
        self.last_run_at = last


def test_is_due_variants():
    assert is_due(_F(None, None), NOW) is False
    assert is_due(_F("daily", None), NOW) is True
    assert is_due(_F("daily", NOW - dt.timedelta(hours=2)), NOW) is False
    assert is_due(_F("daily", NOW - dt.timedelta(hours=25)), NOW) is True
    assert is_due(_F("30m", NOW - dt.timedelta(minutes=40)), NOW) is True
    assert is_due(_F("weekly", NOW - dt.timedelta(days=2)), NOW) is False


def test_reconcile_runs_only_due(session):
    due = create_data_flow(session, owner_kind="internal", owner_id="t",
                           target={"ref": "x"}, cadence="daily")
    recent = create_data_flow(session, owner_kind="internal", owner_id="t",
                              target={"ref": "y"}, cadence="daily")
    session.commit()
    # make `recent` not due: set last_run_at to just now
    r = session.get(type(due), recent.id)
    r.last_run_at = NOW - dt.timedelta(minutes=5)
    session.commit()

    ran = {}
    def nf(*, message, channels, subject=None):
        ran["x"] = True
        return {"sent": 0, "failed": 0, "skipped": 0, "results": []}
    out = reconcile_once(session, now=NOW,
                         row_reader=lambda fl: [{"d": 1}], notify_fn=nf)
    ids_ran = [r["flow_id"] for r in out["ran"]]
    assert due.id in ids_ran and recent.id not in ids_ran
    assert recent.id in out["skipped"]


def test_default_reader_empty_when_no_concept(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "no-such-concept"})
    session.commit()
    assert default_existing_reader(session, f) == []
