"""Hub-side edge face: pairing + observation delivery.

Mounted under ``/edge`` by the composite ASGI. The delivery endpoint writes
through the existing ``fetch.cache.write_cache`` — the same store and the same
``(concept, entity, date, source)`` key the cloud path uses, so a graph query
cannot tell the two placements apart.
"""
from __future__ import annotations

import hmac
import os

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.edge import pairing
from fd_open_data_mcp.fetch.cache import write_cache
from fd_open_data_mcp.models import Source

ADMIN_TOKEN_ENV = "EDGE_API_TOKEN"


class _EdgeRestError(Exception):
    def __init__(self, status_code: int, payload: dict) -> None:
        super().__init__(payload.get("error", "edge_rest_error"))
        self.status_code = status_code
        self.payload = payload


app = FastAPI(title="fd-open-data-mcp edge face")


@app.exception_handler(_EdgeRestError)
async def _edge_error_handler(request: Request, exc: _EdgeRestError) -> JSONResponse:
    return JSONResponse(exc.payload, status_code=exc.status_code)


def _session():
    db = get_database()
    s = db.get_session()
    try:
        yield s
    finally:
        s.close()


def _require_admin(authorization: str = Header(default="")) -> None:
    token = os.environ.get(ADMIN_TOKEN_ENV, "").strip()
    if not token:
        raise _EdgeRestError(503, {"error": "edge_admin_disabled",
                                   "detail": f"{ADMIN_TOKEN_ENV} is not configured"})
    presented = authorization.removeprefix("Bearer ").strip()
    if not hmac.compare_digest(presented, token):
        raise _EdgeRestError(401, {"error": "unauthorized"})


class PairBody(BaseModel):
    token: str
    label: str | None = None


class ObservationRow(BaseModel):
    concept_id: int
    entity_type: str
    entity_id: int
    date: str
    value: object
    unit: str | None = None
    granularity: str = "day"


class ObservationsBody(BaseModel):
    provider: str
    status: str = "ok"  # ok | no_data | edge_unreachable
    observations: list[ObservationRow] = Field(default_factory=list)
    error: str | None = None


class RevokeBody(BaseModel):
    key_id: int


@app.post("/edge/pair")
def pair_endpoint(body: PairBody, session: Session = Depends(_session)):
    try:
        return pairing.redeem_pairing_token(session, body.token, label=body.label)
    except pairing.EdgeAuthError as exc:
        raise _EdgeRestError(401, {"error": "pair_rejected", "detail": str(exc)})


@app.post("/edge/observations")
def observations_endpoint(body: ObservationsBody,
                          x_fd_edge_key: str = Header(default=""),
                          session: Session = Depends(_session)):
    try:
        key_row = pairing.verify_connector_key(session, x_fd_edge_key)
    except pairing.EdgeAuthError as exc:
        raise _EdgeRestError(401, {"error": "unauthorized", "detail": str(exc)})

    # A key authorizes exactly the provider it was paired for. An unbound key
    # (legacy row) fails closed rather than writing anywhere.
    if not key_row.provider_name:
        raise _EdgeRestError(403, {"error": "key_not_bound",
                                   "detail": "connector key is not bound to a provider; re-pair it"})
    if key_row.provider_name != body.provider:
        raise _EdgeRestError(403, {"error": "provider_mismatch",
                                   "detail": f"key is bound to {key_row.provider_name!r}, "
                                             f"not {body.provider!r}"})

    src = session.query(Source).filter_by(name=body.provider).first()
    if src is None or src.placement != "edge":
        raise _EdgeRestError(404, {"error": "not_an_edge_provider",
                                   "detail": f"{body.provider!r} is not a declared edge provider"})

    if body.status != "ok":
        # Honest failure: record the outcome and write nothing (an empty
        # observation list must never be mistaken for "no data").
        pairing.mark_provider_state(session, body.provider, body.status, body.error)
        return {"provider": body.provider, "accepted": False, "written": 0}

    written = dropped = 0
    for row in body.observations:
        stored = write_cache(
            session, row.concept_id, row.entity_type, row.entity_id, row.date,
            str(row.value), row.unit, body.provider, granularity=row.granularity)
        if stored is None:
            dropped += 1
        else:
            written += 1
    pairing.mark_provider_state(
        session, body.provider, "ok" if dropped == 0 else "write_failed",
        None if dropped == 0 else f"dropped {dropped} of {dropped + written} observations")
    payload = {"provider": body.provider, "accepted": dropped == 0,
               "written": written, "dropped": dropped}
    if dropped:
        # Never report a fully/partly dropped batch as accepted: a runner that
        # sees accepted=True would not retry what the hub refused to store.
        payload["error"] = "partial_write" if written else "write_rejected"
        return JSONResponse(payload, status_code=207)
    return payload


@app.post("/edge/revoke")
def revoke_endpoint(body: RevokeBody, session: Session = Depends(_session),
                    _: None = Depends(_require_admin)):
    try:
        return pairing.revoke_connector_key(session, body.key_id)
    except pairing.EdgeAuthError as exc:
        raise _EdgeRestError(404, {"error": "unknown_key", "detail": str(exc)})


@app.get("/edge/health")
def health():
    return {"ok": True}
