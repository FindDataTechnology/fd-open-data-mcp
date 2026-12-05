"""Data-flow object CRUD + one-round execution (data-flow-steward)."""
from __future__ import annotations

import datetime as _dt

from fd_open_data_mcp.dataflow import (
    create_data_flow, update_data_flow, list_data_flows, get_data_flow,
    run_data_flow_round, _build_message,
)
from fd_open_data_mcp.dataflow_reconcile import default_existing_reader
from fd_open_data_mcp.models import DataFlow


def test_create_list_get_owner_scoped(session):
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "gdp"}, cadence="daily",
                         delivery_targets=[{"channel": "im", "binding_id": "b", "chat_key": "k"}])
    session.commit()
    assert list_data_flows(session, owner_kind="wire", owner_id="c42")
    assert get_data_flow(session, owner_kind="wire", owner_id="c42", flow_id=f.id)
    assert get_data_flow(session, owner_kind="wire", owner_id="c99", flow_id=f.id) is None


def test_update_owned_only(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"})
    session.commit()
    upd = update_data_flow(session, owner_kind="internal", owner_id="t",
                           flow_id=f.id, cadence="weekly")
    assert upd.cadence == "weekly"
    assert update_data_flow(session, owner_kind="internal", owner_id="other",
                            flow_id=f.id, cadence="monthly") is None


def test_round_with_reader_and_notify(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "price"}, cadence="daily",
                         delivery_targets=[{"channel": "webhook", "url": "https://hook"}])
    session.commit()
    sent = {}
    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
        sent["n"] = len(channels); return {"sent": 1, "failed": 0, "skipped": 0, "results": []}
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: [{"date": "2026-12-01", "value": 9.9}],
        notify_fn=nf)
    session.commit()
    assert out["status"] == "ok" and out["rows"] == 1 and sent["n"] == 1
    assert session.get(DataFlow, f.id).last_outcome == "ok"


def test_round_no_reader_is_explicit_not_silent(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"})
    session.commit()
    out = run_data_flow_round(session, f.id)  # no row_reader
    assert out["status"] == "no_reader"
    assert session.get(DataFlow, f.id).last_outcome == "no_reader"


def test_round_paused_skips(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t", target={"ref": "x"})
    update_data_flow(session, owner_kind="internal", owner_id="t", flow_id=f.id, status="paused")
    session.commit()
    assert run_data_flow_round(session, f.id)["status"] == "paused"


def test_round_dashboard_skipped_when_unwired(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, dashboard_ref="dash-1")
    session.commit()
    out = run_data_flow_round(
        session, f.id, row_reader=lambda fl: [{"a": 1}],
        notify_fn=lambda **k: {"sent": 1, "failed": 0, "skipped": 0, "results": []})
    # dashboard_ref set + no updater → delegated (unverified), not ok
    assert out["dashboard"]["status"] == "delegated"
    assert out["status"] == "dashboard_unverified"


# ── dataflow-failed-round-keeps-slot ─────────────────────────────────────────

def test_failed_round_does_not_advance_last_run_at(session):
    """Failed round keeps last_run_at unchanged; last_attempt_at advances."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, cadence="daily")
    session.commit()
    # first: refresh fails
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: (_ for _ in ()).throw(RuntimeError("source boom")),
        notify_fn=lambda **k: {"sent": 0, "failed": 0, "skipped": 0, "results": []})
    session.commit()
    flow = session.get(DataFlow, f.id)
    assert out["status"] == "refresh_failed"
    assert flow.last_run_at is None  # not advanced
    assert flow.last_attempt_at is not None  # attempt recorded
    assert flow.consecutive_failures == 1

    # second: successful round → last_run_at advances, consecutive_failures resets
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: [{"v": 1}],
        notify_fn=lambda **k: {"sent": 1, "failed": 0, "skipped": 0, "results": []})
    session.commit()
    flow = session.get(DataFlow, f.id)
    assert out["status"] == "ok"
    assert flow.last_run_at is not None
    assert flow.consecutive_failures == 0


def test_nothing_delivered_is_not_ok(session):
    """sent=0, failed=0, skipped>0 → nothing_delivered, not ok."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, cadence="daily",
                         delivery_targets=[{"channel": "im", "binding_id": "b"}])
    session.commit()
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: [{"v": 1}],
        notify_fn=lambda **k: {"sent": 0, "failed": 0, "skipped": 1,
                               "results": [{"channel": "im", "status": "skipped",
                                            "reason": "not_bound"}]})
    session.commit()
    flow = session.get(DataFlow, f.id)
    assert out["status"] == "nothing_delivered"
    assert flow.last_outcome == "nothing_delivered"
    assert flow.last_error == "not_bound"
    assert flow.last_run_at is None  # doesn't advance on failure
    assert flow.consecutive_failures == 1


def test_nothing_delivered_after_binding_becomes_ok(session):
    """After binding a channel, the next round should be ok."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, cadence="daily",
                         delivery_targets=[{"channel": "webhook", "url": "https://hook"}])
    session.commit()
    # first: skipped
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: [{"v": 1}],
        notify_fn=lambda **k: {"sent": 0, "failed": 0, "skipped": 1,
                               "results": [{"channel": "webhook", "status": "skipped",
                                            "reason": "no_url"}]})
    session.commit()
    assert session.get(DataFlow, f.id).last_outcome == "nothing_delivered"
    # second: sent
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda flow: [{"v": 2}],
        notify_fn=lambda **k: {"sent": 1, "failed": 0, "skipped": 0, "results": []})
    session.commit()
    assert out["status"] == "ok"
    flow = session.get(DataFlow, f.id)
    assert flow.last_outcome == "ok"
    assert flow.consecutive_failures == 0


# ── dataflow-read-leg-honesty ───────────────────────────────────────────────

def test_reader_returns_reason_for_no_ref(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={})
    session.commit()
    rows, reason = default_existing_reader(session, f)
    assert rows == [] and reason == "no_ref"


def test_reader_returns_reason_for_concept_not_found(session):
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "nonexistent"})
    session.commit()
    rows, reason = default_existing_reader(session, f)
    assert rows == [] and reason == "concept_not_found"


def test_target_invalid_does_not_run_notify(session):
    """concept_not_found → target_invalid, skip notify."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "totally-bogus"}, cadence="daily",
                         delivery_targets=[{"channel": "webhook", "url": "https://h"}])
    session.commit()
    notify_called = []
    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
        notify_called.append(True)
        return {"sent": 0, "failed": 0, "skipped": 0, "results": []}
    out = run_data_flow_round(
        session, f.id,
        row_reader=lambda fl: default_existing_reader(session, fl),
        notify_fn=nf)
    session.commit()
    assert out["status"] == "target_invalid"
    assert not notify_called  # notify not called for invalid target
    flow = session.get(DataFlow, f.id)
    assert flow.last_outcome == "target_invalid"
    assert flow.last_error == "concept_not_found"


def test_message_shows_staleness(session):
    """Message includes date and staleness hint."""
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"}, cadence="daily")
    session.commit()
    old_date = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=45)).strftime("%Y-%m-%d")
    message = _build_message(f, [{"date": old_date, "value": 1.0}])
    assert "最新" in message
    assert "45" in message
    assert "陈旧" in message
