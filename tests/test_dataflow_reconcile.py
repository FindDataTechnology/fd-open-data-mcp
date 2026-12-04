"""Data-flow reconciler: cadence due-check + tick (data-flow-steward 5.1)."""
from __future__ import annotations

import datetime as dt

from fd_open_data_mcp.dataflow import create_data_flow, update_data_flow
from fd_open_data_mcp.dataflow_reconcile import (
    is_due, reconcile_once, default_existing_reader,
    has_yizuo_dashboard_capability,
)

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
    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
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
    rows, reason = default_existing_reader(session, f)
    assert rows == [] and reason == "concept_not_found"


def _notify_stub(*, message, channels, subject=None, owner_kind=None, owner_id=None):
    return {"sent": 0, "failed": 0, "skipped": 0, "results": []}


class _F_kind:
    def __init__(self, kind):
        self.source_kind = kind


def test_capability_is_source_kind_bound():
    # 壹座 can bind the catalog read tool; a crawl-task source has no binding.
    assert has_yizuo_dashboard_capability(_F_kind("existing")) is True
    assert has_yizuo_dashboard_capability(_F_kind("crawl")) is False


def test_reconciler_fallback_refreshes_dashboard_without_yizuo_capability(session):
    # 4.3: a crawl-sourced flow is not bindable by 壹座 chart-refresh, so the
    # reconciler must still run and refresh its dashboard itself.
    flow = create_data_flow(session, owner_kind="internal", owner_id="t",
                            target={"ref": "x"}, source_kind="crawl",
                            dashboard_ref="self:1", cadence="daily")
    session.commit()
    calls = []

    def upd(f, rows):
        calls.append((f.id, rows))

    out = reconcile_once(session, now=NOW, row_reader=lambda fl: [],
                         notify_fn=_notify_stub, dashboard_update=upd)
    assert [r["flow_id"] for r in out["ran"]] == [flow.id]
    assert calls == [(flow.id, [])]
    session.refresh(flow)
    assert flow.last_outcome == "ok"


def test_reconciler_leaves_yizuo_capable_dashboard_to_chart_refresh(session):
    # An existing/catalog flow is 壹座-bindable; the reconciler must not
    # double-refresh it (chart-refresh owns that dashboard).
    flow = create_data_flow(session, owner_kind="internal", owner_id="t",
                            target={"ref": "x"}, source_kind="existing",
                            dashboard_ref="dashboard-1", cadence="daily")
    session.commit()
    calls = []

    def upd(f, rows):
        calls.append((f.id, rows))

    out = reconcile_once(session, now=NOW, row_reader=lambda fl: [],
                         notify_fn=_notify_stub, dashboard_update=upd)
    assert [r["flow_id"] for r in out["ran"]] == [flow.id]
    assert calls == []


def test_missed_periods_tracked(session):
    """Reconciler tracks missed periods when elapsed > 2×interval."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, cadence="daily")
    session.commit()
    # set last_run_at to 3 days ago (3 missed daily rounds)
    from fd_open_data_mcp.models import DataFlow
    flow = session.get(DataFlow, f.id)
    flow.last_run_at = NOW - dt.timedelta(days=3)
    flow.last_attempt_at = NOW - dt.timedelta(days=3)
    flow.consecutive_failures = 0
    session.commit()

    out = reconcile_once(session, now=NOW,
                         row_reader=lambda fl: [],
                         notify_fn=_notify_stub)
    session.refresh(flow)
    # must have run (due) and tracked missed
    assert flow.missed >= 2  # at least 2 missed rounds
    assert flow.last_missed_at is not None
