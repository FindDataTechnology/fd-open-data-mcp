"""Edge placement chain probe (unify-data-provider-plane 6.1).

Chain: issue pairing token -> redeem long key -> deliver one observation through
the hub's ``/edge/observations`` face -> read it back from the shared store ->
revoke -> the same key is rejected.

Exit codes (chain-electrification, four states):
  0 ok                delivery, readback and revocation all behaved
  1 violation         a hop disagrees (no row, wrong shape, revocation ineffective)
  2 cannot-judge      DB/schema unreadable, or the probe write was rejected
  3 not-electrified   no ``placement=edge`` provider exists yet

Usage:
    FD_OPEN_DATA_MCP_DATABASE_URL=... python -m fd_open_data_mcp.probe.edge_chain
"""
from __future__ import annotations

import sys

PROBE_DATE = "1900-01-01"
PROBE_MARKER = "chain-probe:edge-placement"


def classify(ev: dict) -> tuple[int, str]:
    if ev.get("db") != "ok":
        return 2, f"cannot-judge: {ev.get('db_error') or 'database unreadable'}"
    if not ev.get("edge_sources"):
        return 3, "not-electrified: no placement=edge provider is registered"
    if not ev.get("probe_writable", True):
        return 2, f"cannot-judge: probe write rejected ({ev.get('write_error')})"
    row = ev.get("row") or {}
    if not row:
        return 1, "violation: delivered observation not readable from the shared store"
    if str(row.get("value")) != "1" or row.get("source_used") != ev.get("provider"):
        return 1, (f"violation: row shape drifted value={row.get('value')!r} "
                   f"source={row.get('source_used')!r}")
    if ev.get("revoked_post_status") != 401:
        return 1, ("violation: revoked key still accepted "
                   f"(status={ev.get('revoked_post_status')!r})")
    return 0, (f"ok: {ev['provider']} delivered + read back; revoked key rejected")


def collect_evidence(session_factory, client=None) -> dict:
    from fd_open_data_mcp.edge import pairing
    from fd_open_data_mcp.models import Concept, SemanticObservation, Source

    ev: dict = {"db": "ok"}
    cleanup = {"obs_id": None, "key_id": None}
    try:
        s = session_factory()
        try:
            ev["edge_sources"] = (s.query(Source)
                                  .filter(Source.placement == "edge").count())
            src = (s.query(Source).filter(Source.placement == "edge").first())
            concept = s.query(Concept).first()
            if src is None or concept is None:
                return ev
            provider = src.name
            ev["provider"] = provider
            key = pairing.redeem_pairing_token(
                s, pairing.issue_pairing_token(
                    s, provider, label=PROBE_MARKER)["token"],
                label=PROBE_MARKER)["key"]
            cleanup["key_id"] = pairing.verify_connector_key(s, key).id
            concept_id = concept.id
            # The write gate rejects a unit that contradicts the concept's
            # declared unit, so the probe must echo that declaration.
            probe_unit = (concept.unit or "").strip() or "probe"
        finally:
            s.close()

        if client is None:
            from fastapi.testclient import TestClient

            from fd_open_data_mcp.edge.rest import app
            client = TestClient(app)

        delivered = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
            "provider": provider, "status": "ok",
            "observations": [{"concept_id": concept_id, "entity_type": "country",
                              "entity_id": 0, "date": PROBE_DATE, "value": "1",
                              "unit": probe_unit}],
        })
        if delivered.status_code != 200:
            ev["db"] = "unreachable"
            ev["db_error"] = f"delivery HTTP {delivered.status_code}"
            return ev
        body = delivered.json()
        if not body.get("written"):
            ev["probe_writable"] = False
            ev["write_error"] = "delivery wrote no row (retention contract rejected it?)"
            return ev

        reader = session_factory()
        try:
            obs = (reader.query(SemanticObservation)
                   .filter_by(concept_id=concept_id, entity_type="country",
                              entity_id=0, date=PROBE_DATE, source_used=provider)
                   .first())
            ev["row"] = obs.toDict() if obs else None
            cleanup["obs_id"] = obs.id if obs else None
        finally:
            reader.close()

        writer = session_factory()
        try:
            pairing.revoke_connector_key(writer, cleanup["key_id"])
        finally:
            writer.close()
        rejected = client.post("/edge/observations", headers={"X-FD-Edge-Key": key}, json={
            "provider": provider, "status": "ok", "observations": [],
        })
        ev["revoked_post_status"] = rejected.status_code
    except Exception as exc:  # noqa: BLE001 - unreadable probe => cannot-judge
        ev = {"db": "unreachable", "db_error": f"{type(exc).__name__}: {exc}"}
    finally:
        _cleanup(session_factory, cleanup)
    return ev


def _cleanup(session_factory, cleanup: dict) -> None:
    from fd_open_data_mcp.models import EdgeConnectorKey, EdgePairingToken, SemanticObservation

    try:
        s = session_factory()
        try:
            if cleanup.get("obs_id"):
                row = s.get(SemanticObservation, cleanup["obs_id"])
                if row is not None:
                    s.delete(row)
            if cleanup.get("key_id"):
                row = s.get(EdgeConnectorKey, cleanup["key_id"])
                if row is not None:
                    s.delete(row)
            s.query(EdgePairingToken).filter_by(label=PROBE_MARKER).delete()
            s.commit()
        finally:
            s.close()
    except Exception:  # noqa: BLE001 - cleanup must not mask the verdict
        pass


def main() -> int:
    from fd_open_data_mcp.db import get_database

    ev = collect_evidence(get_database().get_session)
    code, note = classify(ev)
    print(f"{code} {note}")
    return code


if __name__ == "__main__":
    sys.exit(main())
