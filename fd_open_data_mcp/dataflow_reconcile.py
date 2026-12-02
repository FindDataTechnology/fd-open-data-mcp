"""Data-flow reconciler (data-flow-steward 5.1): run due flows each cadence tick.

Entrypoint ``python -m fd_open_data_mcp.dataflow_reconcile`` (k8s CronJob, same
15-min cadence as the crawl reconciler). Per tick: for each ACTIVE flow whose
cadence is due, run one round (refresh -> notify -> dashboard) via
``dataflow.run_data_flow_round``.

Existing-source reader reads real rows from ``semantic_observations`` (by the
flow target's concept code) — the platform's own data, not a stub. Dashboard
updating is injected; absent ⇒ skipped explicitly (no silent success).

Dashboard refresh ownership: 壹座 chart-refresh can only follow an allowlisted
MCP read tool (``chart-bindings.js`` binds ``fd-open-data-mcp.read_series`` over
the catalog). A flow on an ``existing`` source has such a binding, so 壹座 owns
its dashboard; a ``crawl``-task source has none, so the reconciler keeps
refreshing that flow's dashboard itself (the fallback).
"""
from __future__ import annotations

import datetime as _dt
import logging
import sys

logger = logging.getLogger("fd_open_data_mcp.dataflow_reconcile")

_INTERVALS = {"hourly": 3600, "daily": 86400, "weekly": 604800}

# Source kinds 壹座 chart-refresh can follow (bindable MCP read tools).
YIZUO_DASHBOARD_SOURCE_KINDS = ("existing",)


def _interval_seconds(cadence: str | None) -> int | None:
    if not cadence:
        return None
    c = cadence.strip().lower()
    if c in _INTERVALS:
        return _INTERVALS[c]
    # Xm / Xh / Xd
    try:
        unit = c[-1]
        n = int(c[:-1])
    except (ValueError, IndexError):
        return None
    mult = {"m": 60, "h": 3600, "d": 86400}.get(unit)
    return n * mult if mult else None


def is_due(flow, now: _dt.datetime) -> bool:
    """A flow is due when its cadence interval has elapsed since last_run_at."""
    interval = _interval_seconds(flow.cadence)
    if interval is None:
        return False  # no cadence ⇒ manual only
    if flow.last_run_at is None:
        return True
    last = flow.last_run_at
    if last.tzinfo is None:
        last = last.replace(tzinfo=_dt.timezone.utc)
    return (now - last).total_seconds() >= interval


def default_existing_reader(session, flow) -> list[dict]:
    """Read the platform's own observations for the flow target's concept code.

    Returns up to 20 latest rows (ascending by date). Empty when the target code
    has no observations — an empty result is the honest answer, not an error.
    """
    from fd_open_data_mcp.models import Concept, SemanticObservation

    ref = (flow.target or {}).get("ref") or (flow.target or {}).get("concept")
    if not ref:
        return []
    concept = session.query(Concept).filter(Concept.code == ref).first()
    if concept is None:
        return []
    rows = (session.query(SemanticObservation)
            .filter(SemanticObservation.concept_id == concept.id)
            .order_by(SemanticObservation.date.desc())
            .limit(20).all())
    out = [{"date": r.date, "value": r.value, "unit": r.unit,
            "entity_id": r.entity_id, "source": r.source_used} for r in reversed(rows)]
    return out


def has_yizuo_dashboard_capability(flow) -> bool:
    """True when 壹座 chart-refresh can own this flow's dashboard refresh.

    壹座 binds only allowlisted MCP read tools; an ``existing`` catalog source is
    served by ``read_series``, a crawl-task source is not.
    """
    return (flow.source_kind or "") in YIZUO_DASHBOARD_SOURCE_KINDS


def reconcile_once(session, *, now=None, row_reader=None, notify_fn=None,
                   dashboard_update=None) -> dict:
    """Run one reconcile tick. Returns a summary."""
    from fd_open_data_mcp.models import DataFlow
    from fd_open_data_mcp.dataflow import run_data_flow_round

    now = now or _dt.datetime.now(_dt.timezone.utc)
    reader = row_reader or (lambda fl: default_existing_reader(session, fl))
    flows = session.query(DataFlow).filter(DataFlow.status == "active").all()
    ran, skipped = [], []
    for flow in flows:
        if not is_due(flow, now):
            skipped.append(flow.id)
            continue
        # 壹座 chart-refresh owns 壹座-capable dashboards; keep the reconciler's
        # own refresh only for backend sources 壹座 cannot bind (4.3 fallback).
        upd = dashboard_update
        if upd is not None and has_yizuo_dashboard_capability(flow):
            upd = None
        try:
            out = run_data_flow_round(session, flow.id, row_reader=reader,
                                      notify_fn=notify_fn,
                                      dashboard_update=upd,
                                      initiator="scheduler")
            session.commit()
            ran.append({"flow_id": flow.id, "status": out.get("status")})
        except Exception as exc:  # noqa: BLE001 — one flow must not sink the tick
            session.rollback()
            logger.warning("data-flow %s round failed: %s", flow.id, exc)
            ran.append({"flow_id": flow.id, "status": "error", "error": str(exc)[:200]})
    return {"ran": ran, "skipped": skipped, "total": len(flows)}


def main() -> int:
    import json
    from fd_open_data_mcp.db import get_database
    logging.basicConfig(level=logging.INFO)
    session = get_database().get_session()
    try:
        summary = reconcile_once(session)
    finally:
        session.close()
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
