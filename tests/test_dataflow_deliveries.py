"""Data-flow delivery history: per-attempt audit rows + owner-scoped query (4.3)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

from fd_open_data_mcp.dataflow import (
    create_data_flow, list_data_flow_deliveries, run_data_flow_round,
)
from fd_open_data_mcp.models import Base, DataFlow, DataFlowDelivery
from fd_open_data_mcp.notify import notify

VERSIONS = Path(__file__).resolve().parent.parent / "alembic" / "versions"


def _notify_with(http_status=200):
    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
        return notify(message=message, channels=channels, subject=subject,
                      owner_kind=owner_kind, owner_id=owner_id,
                      http_post=lambda *a: http_status,
                      smtp_send=lambda *a: None)
    return nf


def test_round_writes_one_row_per_channel_with_outcome(session, monkeypatch):
    monkeypatch.delenv("FD_ALERT_SMTP_HOST", raising=False)
    monkeypatch.delenv("SMTP_HOST", raising=False)
    f = create_data_flow(
        session, owner_kind="wire", owner_id="c42", target={"ref": "gdp"},
        delivery_targets=[
            {"channel": "webhook", "url": "https://hook/x"},
            {"channel": "email", "to": ["a@b.c"]},
        ])
    session.commit()
    run_data_flow_round(session, f.id,
                        row_reader=lambda flow: [{"v": 1}],
                        notify_fn=_notify_with())
    session.commit()

    rows = (session.query(DataFlowDelivery)
            .filter(DataFlowDelivery.flow_id == f.id)
            .order_by(DataFlowDelivery.id).all())
    assert [(r.channel, r.status) for r in rows] == [
        ("webhook", "sent"), ("email", "skipped")]
    assert rows[0].target == "https://hook/x"
    assert rows[1].target == "a@b.c"
    assert rows[1].error == "email_unavailable"
    assert rows[0].message_digest and rows[0].message_digest == rows[1].message_digest
    # The whole round keeps its last_outcome summary.
    assert session.get(DataFlow, f.id).last_outcome == "ok"


def test_failed_channel_is_logged_as_failed(session):
    def hp(url, body, headers):
        raise RuntimeError("boom")
    f = create_data_flow(session, owner_kind="internal", owner_id="t",
                         target={"ref": "x"},
                         delivery_targets=[{"channel": "webhook", "url": "https://bad"}])
    session.commit()
    run_data_flow_round(
        session, f.id, row_reader=lambda flow: [],
        notify_fn=lambda *, message, channels, subject=None, owner_kind=None,
        owner_id=None: notify(
            message=message, channels=channels, subject=subject,
            owner_kind=owner_kind, owner_id=owner_id, http_post=hp))
    session.commit()
    row = session.query(DataFlowDelivery).filter_by(flow_id=f.id).one()
    assert row.status == "failed" and row.error == "boom"


def test_round_empty_targets_resolves_owner_and_logs(session, monkeypatch):
    """Empty delivery_targets must resolve the flow owner's bound channel."""
    monkeypatch.delenv("FD_OWNER_NOTIFY_URL", raising=False)
    monkeypatch.setenv("FD_BOT_URL", "https://bot")
    monkeypatch.setenv("FD_BOT_TENANT_TOKEN", "tk")
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "gdp"})  # no delivery_targets
    session.commit()

    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
        return notify(message=message, channels=channels, subject=subject,
                      owner_kind=owner_kind, owner_id=owner_id,
                      channel_resolver=lambda k, i: [
                          {"channel": "im", "binding_id": "b", "chat_key": "c"}],
                      http_post=lambda *a: 200)

    out = run_data_flow_round(session, f.id,
                              row_reader=lambda flow: [{"v": 1}], notify_fn=nf)
    session.commit()
    assert out["delivery"]["sent"] == 1
    row = session.query(DataFlowDelivery).filter_by(flow_id=f.id).one()
    assert (row.channel, row.status) == ("im", "sent")


def test_round_empty_targets_unbound_logs_skipped_not_bound(session, monkeypatch):
    """Nothing bound is an honest audit row, not a silent no-op."""
    monkeypatch.delenv("FD_OWNER_NOTIFY_URL", raising=False)
    monkeypatch.delenv("FD_CHANNEL_INDEX_URL", raising=False)
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "gdp"})
    session.commit()
    out = run_data_flow_round(session, f.id,
                              row_reader=lambda flow: [{"v": 1}],
                              notify_fn=notify)
    session.commit()
    assert out["delivery"]["skipped"] == 1
    row = session.query(DataFlowDelivery).filter_by(flow_id=f.id).one()
    assert (row.channel, row.status, row.error) == ("im", "skipped", "not_bound")


def test_round_owner_endpoint_channel_failure_is_persisted(session, monkeypatch):
    """The platform's per-channel body, not the HTTP 2xx, decides the outcome."""
    monkeypatch.setenv("FD_OWNER_NOTIFY_URL", "https://paas/api/bots/relay/owner")
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "gdp"})
    session.commit()
    body = json.dumps({"results": [
        {"channel": "wecom", "ok": False, "reason": "wecom_81013_user_invalid"}]})

    def nf(*, message, channels, subject=None, owner_kind=None, owner_id=None):
        return notify(message=message, channels=channels, subject=subject,
                      owner_kind=owner_kind, owner_id=owner_id,
                      http_post=lambda *a: (200, body))

    out = run_data_flow_round(session, f.id,
                              row_reader=lambda flow: [{"v": 1}], notify_fn=nf)
    session.commit()
    assert out["delivery"]["sent"] == 0 and out["delivery"]["failed"] == 1
    row = session.query(DataFlowDelivery).filter_by(flow_id=f.id).one()
    assert (row.channel, row.status, row.error) == (
        "wecom", "failed", "wecom_81013_user_invalid")
    assert session.get(DataFlow, f.id).last_outcome == "delivery_failed"


def test_delivery_query_is_owner_scoped_and_paginates(session):
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "x"},
                         delivery_targets=[{"channel": "webhook", "url": "https://h"}])
    session.commit()
    for _ in range(3):
        run_data_flow_round(session, f.id, row_reader=lambda flow: [],
                            notify_fn=_notify_with())
    session.commit()

    owned = list_data_flow_deliveries(session, owner_kind="wire", owner_id="c42",
                                      flow_id=f.id)
    assert len(owned) == 3 and all(r["flow_id"] == f.id for r in owned)
    assert list_data_flow_deliveries(session, owner_kind="wire", owner_id="c99",
                                     flow_id=f.id) is None
    page = list_data_flow_deliveries(session, owner_kind="wire", owner_id="c42",
                                     flow_id=f.id, limit=2, offset=2)
    assert len(page) == 1


def test_delivery_records_and_exposes_initiator(session):
    f = create_data_flow(session, owner_kind="wire", owner_id="c42",
                         target={"ref": "x"},
                         delivery_targets=[{"channel": "webhook", "url": "https://h"}])
    session.commit()
    run_data_flow_round(session, f.id, row_reader=lambda flow: [],
                        notify_fn=_notify_with(), initiator="user:alice")
    run_data_flow_round(session, f.id, row_reader=lambda flow: [],
                        notify_fn=_notify_with())  # scheduler default
    session.commit()

    rows = list_data_flow_deliveries(session, owner_kind="wire", owner_id="c42",
                                     flow_id=f.id)
    # newest first: default-scheduler row, then the explicit actor.
    assert [r["initiator"] for r in rows] == ["scheduler", "user:alice"]
    assert all(r["owner_id"] == "c42" for r in rows)


def test_migration_0031_adds_initiator(session):
    spec = importlib.util.spec_from_file_location(
        "mig_0031", VERSIONS / "0031_data_flow_delivery_initiator.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0031_data_flow_delivery_initiator"
    assert mod.down_revision == "0030_data_flow_deliveries"
    assert "initiator" in Base.metadata.tables["data_flow_deliveries"].columns

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    with Operations.context(MigrationContext.configure(session.connection())):
        mod.upgrade()    # PG-only DDL: no-op on sqlite, must not raise
        mod.downgrade()


def test_migration_revision_chains_and_is_sqlite_noop(session):
    spec = importlib.util.spec_from_file_location(
        "mig_0030", VERSIONS / "0030_data_flow_deliveries.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == "0030_data_flow_deliveries"
    assert mod.down_revision == "0029_data_flows"
    assert "data_flow_deliveries" in Base.metadata.tables

    from alembic.migration import MigrationContext
    from alembic.operations import Operations
    with Operations.context(MigrationContext.configure(session.connection())):
        mod.upgrade()    # PG-only DDL: no-op on sqlite, must not raise
        mod.downgrade()
