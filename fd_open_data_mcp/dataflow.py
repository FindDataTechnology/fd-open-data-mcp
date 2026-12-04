"""Data-flow steward core (data-flow-steward): the long-lived monitored flow.

A DataFlow binds target + source resolution + cadence + delivery targets +
dashboard. The pack's agent creates/edits it; the platform scheduler calls
``run_data_flow_round`` each cadence point to refresh, notify, and refresh the
dashboard. Owner-scoped like crawl_tasks; cross-owner access is refused.

ships-dark: the "existing source" reader and the dashboard updater are injected;
without them a round records an explicit ``no_reader`` / skips the dashboard —
never a silent success.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import logging

from fd_open_data_mcp.notify import notify as _notify

logger = logging.getLogger(__name__)

VALID_SOURCE_KINDS = ("existing", "crawl")


# ── CRUD (owner-scoped) ─────────────────────────────────────────────────────
def create_data_flow(session, *, owner_kind: str, owner_id: str, target: dict,
                     source_kind: str = "existing", source_ref=None,
                     cadence=None, delivery_targets=None, dashboard_ref=None,
                     label=None):
    from fd_open_data_mcp.models import DataFlow

    if not owner_id:
        raise ValueError("owner_id is required")
    if source_kind not in VALID_SOURCE_KINDS:
        raise ValueError(f"source_kind must be one of {VALID_SOURCE_KINDS}")
    flow = DataFlow(
        owner_kind=owner_kind, owner_id=owner_id, label=label,
        target=target or {}, source_kind=source_kind, source_ref=source_ref,
        cadence=cadence, delivery_targets=delivery_targets or [],
        dashboard_ref=dashboard_ref, status="active")
    session.add(flow)
    session.flush()
    return flow


def _own_flow(session, owner_kind, owner_id, flow_id):
    from fd_open_data_mcp.models import DataFlow
    flow = session.get(DataFlow, flow_id)
    if flow is None or flow.owner_kind != owner_kind or flow.owner_id != owner_id:
        return None
    return flow


def update_data_flow(session, *, owner_kind: str, owner_id: str, flow_id: int,
                     **fields):
    """Update an owned flow's editable fields. Returns the flow or None."""
    flow = _own_flow(session, owner_kind, owner_id, flow_id)
    if flow is None:
        return None
    for key in ("target", "source_kind", "source_ref", "cadence",
                "delivery_targets", "dashboard_ref", "label", "status"):
        if key in fields and fields[key] is not None:
            setattr(flow, key, fields[key])
    session.flush()
    return flow


def list_data_flows(session, *, owner_kind: str, owner_id: str, limit: int = 50):
    from fd_open_data_mcp.models import DataFlow
    rows = (session.query(DataFlow)
            .filter(DataFlow.owner_kind == owner_kind,
                    DataFlow.owner_id == owner_id)
            .order_by(DataFlow.created_at.desc()).limit(limit).all())
    return [r.toDict() for r in rows]


def get_data_flow(session, *, owner_kind: str, owner_id: str, flow_id: int):
    flow = _own_flow(session, owner_kind, owner_id, flow_id)
    return flow.toDict() if flow else None


# ── one round ───────────────────────────────────────────────────────────────
def _build_message(flow, rows: list[dict], empty_reason: str | None = None) -> str:
    """Build the notification message. Honest about empty data and staleness."""
    target = (flow.target or {}).get("ref") or (flow.target or {}).get("concept") or flow.label or "数据流"
    head = f"【数据流】{target}"
    if not rows:
        if empty_reason == "no_ref":
            return head + "：目标 ref 缺失，请检查数据流配置"
        if empty_reason == "concept_not_found":
            return head + f"：目标指标「{target}」在库里不存在，请检查 ref 拼写"
        if empty_reason == "no_observations":
            return head + "：指标存在但尚无观测数据"
        return head + "：本轮无数据"
    # compute staleness
    latest_date = None
    for r in reversed(rows):
        if r.get("date"):
            latest_date = str(r["date"])[:10]
            break
    stale_hint = ""
    if latest_date:
        try:
            d = _dt.date.fromisoformat(latest_date)
            age_days = (_dt.datetime.now(_dt.timezone.utc).date() - d).days
            cadence = (flow.cadence or "").lower()
            if not cadence:
                cap = 30
            elif cadence in ("hourly",):
                cap = 2
            elif cadence in ("daily", "d"):
                cap = 30
            elif cadence in ("weekly", "w", "7d"):
                cap = 30
            elif cadence.endswith("m"):
                cap = 30
            else:
                cap = 30
            if age_days > cap:
                stale_hint = f"（{age_days} 天前，陈旧）"
            else:
                stale_hint = f"（{age_days} 天前）"
        except (ValueError, TypeError):
            pass
    date_part = f" · 最新 {latest_date}{stale_hint}" if latest_date else ""
    lines = [head + date_part + f" · 本轮 {len(rows)} 行，示例："]
    for r in rows[:5]:
        lines.append("  " + ", ".join(f"{k}={v}" for k, v in list(r.items())[:4]))
    return "\n".join(lines)


# ── delivery history (4.3 audit) ────────────────────────────────────────────
def _delivery_target(ch: dict, kind: str):
    if kind == "webhook":
        return ch.get("url")
    if kind == "im":
        return (ch.get("chat_key") or ch.get("chatKey")
                or ch.get("binding_id") or ch.get("bindingId"))
    if kind == "email":
        to = ch.get("to")
        return ", ".join(to) if isinstance(to, (list, tuple)) else to
    return None


def _log_deliveries(session, flow, message: str, results: list[dict] | None,
                    initiator: str | None = None) -> None:
    """Persist one row per channel attempt from a notify() result batch."""
    from fd_open_data_mcp.models import DataFlowDelivery
    digest = hashlib.sha256((message or "").encode()).hexdigest()[:16]
    channels = flow.delivery_targets or []
    for i, r in enumerate(results or []):
        ch = channels[i] if i < len(channels) else {}
        kind = str(r.get("channel") or "")
        error = r.get("reason")
        if not error and r.get("http_status") is not None:
            error = f"http_{r['http_status']}"
        session.add(DataFlowDelivery(
            flow_id=flow.id, owner_kind=flow.owner_kind, owner_id=flow.owner_id,
            initiator=(initiator or "scheduler")[:255],
            channel=kind[:16] or "unknown", target=_delivery_target(ch, kind),
            status=str(r.get("status") or "failed")[:16],
            error=error, message_digest=digest))
    session.flush()


def list_data_flow_deliveries(session, *, owner_kind: str, owner_id: str,
                              flow_id: int, limit: int = 50,
                              offset: int = 0):
    """Owner-scoped delivery history for one flow (newest first).

    Returns None when the flow is not owned by the caller (cross-owner refused).
    """
    from fd_open_data_mcp.models import DataFlowDelivery
    if _own_flow(session, owner_kind, owner_id, flow_id) is None:
        return None
    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))
    rows = (session.query(DataFlowDelivery)
            .filter(DataFlowDelivery.flow_id == flow_id,
                    DataFlowDelivery.owner_kind == owner_kind,
                    DataFlowDelivery.owner_id == owner_id)
            .order_by(DataFlowDelivery.created_at.desc(),
                      DataFlowDelivery.id.desc())
            .offset(offset).limit(limit).all())
    return [r.toDict() for r in rows]


def run_data_flow_round(session, flow_id: int, *, row_reader=None,
                        client=None, proxy_client=None, notify_fn=None,
                        dashboard_update=None, initiator: str | None = None) -> dict:
    """Run one refresh→evaluate→notify→dashboard round for a flow.

    ``row_reader(flow) -> list[dict] | (list[dict], str) | {"rows": ..., "empty_reason": ...}``
    supplies rows for 'existing' sources.
    ``dashboard_update(flow, rows)`` refreshes the dashboard; absent ⇒ skipped explicitly.
    """
    from fd_open_data_mcp.models import DataFlow
    notify_fn = notify_fn or _notify
    flow = session.get(DataFlow, flow_id)
    if flow is None:
        raise ValueError(f"data flow {flow_id} not found")
    if flow.status != "active":
        return {"flow_id": flow_id, "status": "paused"}

    now = _dt.datetime.now(_dt.timezone.utc)
    flow.last_attempt_at = now

    # 1) resolve rows
    empty_reason = None
    try:
        if flow.source_kind == "crawl" and flow.source_ref:
            from fd_open_data_mcp.intake import run_crawl_task, read_crawl_result
            tid = int(flow.source_ref)
            run_crawl_task(session, tid, client=client, proxy_client=proxy_client)
            rows = read_crawl_result(session, owner_kind=flow.owner_kind,
                                     owner_id=flow.owner_id, task_id=tid)["rows"]
        elif flow.source_kind == "existing":
            if row_reader is None:
                flow.last_outcome = "no_reader"
                flow.last_error = "existing-source reader not configured"
                flow.consecutive_failures = (flow.consecutive_failures or 0) + 1
                session.flush()
                return {"flow_id": flow_id, "status": "no_reader"}
            result = row_reader(flow)
            # reader may return list, tuple (rows, reason), or dict
            if isinstance(result, tuple):
                rows, empty_reason = result
                rows = list(rows or [])
            elif isinstance(result, dict):
                rows = list(result.get("rows") or [])
                empty_reason = result.get("empty_reason")
            else:
                rows = list(result or [])
        else:
            rows = []
    except Exception as exc:  # noqa: BLE001
        flow.last_outcome = "refresh_failed"
        flow.last_error = str(exc)[:300]
        flow.consecutive_failures = (flow.consecutive_failures or 0) + 1
        session.flush()
        return {"flow_id": flow_id, "status": "refresh_failed", "error": str(exc)[:200]}

    # 1b) target_invalid detection (ref missing or concept not found)
    if empty_reason in ("no_ref", "concept_not_found"):
        flow.last_outcome = "target_invalid"
        flow.last_error = empty_reason
        flow.consecutive_failures = (flow.consecutive_failures or 0) + 1
        session.flush()
        return {"flow_id": flow_id, "status": "target_invalid",
                "rows": 0, "empty_reason": empty_reason}

    # 2) build message with staleness and empty_reason
    message = _build_message(flow, rows, empty_reason)

    # 3) notify (per-channel outcomes; single failure doesn't abort others)
    delivery = notify_fn(message=message, channels=flow.delivery_targets or [],
                         subject=flow.label, owner_kind=flow.owner_kind,
                         owner_id=flow.owner_id)
    _log_deliveries(session, flow, message, delivery.get("results"),
                    initiator=initiator)

    # 4) dashboard (optional; skipped explicitly if not wired)
    dash = {"status": "skipped", "reason": "no_dashboard_updater"}
    if dashboard_update is not None and flow.dashboard_ref:
        try:
            dashboard_update(flow, rows)
            dash = {"status": "updated"}
        except Exception as exc:  # noqa: BLE001
            dash = {"status": "failed", "reason": str(exc)[:200]}
    elif flow.dashboard_ref and dashboard_update is None:
        # delegated to 壹座 chart-refresh; no evidence of actual refresh
        dash = {"status": "delegated", "reason": "壹座 chart-refresh 负责，无验证刷新证据"}

    # 5) outcome judgment — explicit three-way delivery check
    sent = delivery.get("sent", 0)
    failed = delivery.get("failed", 0)
    skipped = delivery.get("skipped", 0)

    if failed > 0 and sent == 0 and not skipped:
        flow.last_outcome = "delivery_failed"
    elif sent == 0 and failed == 0 and skipped > 0:
        results = delivery.get("results") or []
        reason = "no_bound_channel"
        for r in results:
            if r.get("status") == "skipped" and r.get("reason"):
                reason = r["reason"]
                break
        flow.last_outcome = "nothing_delivered"
        flow.last_error = reason
    elif dash["status"] == "failed":
        flow.last_outcome = "partial"
    elif dash["status"] == "delegated" and flow.dashboard_ref:
        # dashboard exists but is delegated and unverified
        flow.last_outcome = "dashboard_unverified"
    else:
        flow.last_outcome = "ok"

    # 6) advance last_run_at only on success
    success_outcomes = {"ok", "partial"}
    if flow.last_outcome in success_outcomes:
        flow.last_run_at = now
        flow.consecutive_failures = 0
    else:
        flow.consecutive_failures = (flow.consecutive_failures or 0) + 1

    flow.last_error = flow.last_error if flow.last_outcome in (
        "delivery_failed", "nothing_delivered", "target_invalid",
        "dashboard_unverified") else None
    session.flush()
    return {"flow_id": flow_id, "status": flow.last_outcome,
            "rows": len(rows), "delivery": delivery, "dashboard": dash,
            "empty_reason": empty_reason}
