"""Data-flow object CRUD + one-round execution (data-flow-steward)."""
from __future__ import annotations

from fd_open_data_mcp.dataflow import (
    create_data_flow, update_data_flow, list_data_flows, get_data_flow,
    run_data_flow_round,
)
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
        notify_fn=lambda **k: {"sent": 0, "failed": 0, "skipped": 0, "results": []})
    assert out["dashboard"]["status"] == "skipped"
