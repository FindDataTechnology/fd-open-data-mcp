"""All-source failure keeps the upstream status (fix-dispatch-fetch-error-detail).

A 429/403 must be distinguishable from "the source had no data", so the read
row carries ``error``/``status_code`` instead of a generic string.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from fd_open_data_mcp.errors import FetchError
from fd_open_data_mcp.models import Base, Concept


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    yield session
    session.close()


def _dispatch_raising(db, monkeypatch, exc):
    from fd_open_data_mcp.fetch import dispatch as d

    concept = Concept(code="X", name_en="X", entity_type="stock", frequency="daily")
    db.add(concept)
    db.commit()

    fn = MagicMock()
    fn.command = "cmd"
    fn.parameters = []
    fn.real_sources = None
    fn.id = 1
    fn.source.name = "akshare"
    fn.source.credential = None

    monkeypatch.setattr(
        d, "rank_sources_for_concept",
        lambda session, cid, requested_date=None: [{"source": "akshare"}])
    monkeypatch.setattr(
        d, "resolve_identifier", lambda session, et, eid, src: "X")
    monkeypatch.setattr(
        d, "_bindings_for_source", lambda session, cid, src: [(None, fn)])
    monkeypatch.setattr(d, "_get_real_sources", lambda f: [])
    monkeypatch.setattr(d, "record_fetch_outcome", lambda *a, **k: None)

    def boom(*a, **k):
        raise exc

    monkeypatch.setattr(d, "instrumented_fetch", boom)
    return d.dispatch_one(db, concept.id, "stock", 1, "2024-01-01")


def test_429_is_rate_limited(db, monkeypatch):
    row = _dispatch_raising(
        db, monkeypatch, FetchError("too many requests", status_code=429))
    assert row["error"] == "rate_limited"
    assert row["status_code"] == 429
    assert row["value"] is None


def test_403_is_forbidden(db, monkeypatch):
    row = _dispatch_raising(
        db, monkeypatch, FetchError("blocked", status_code=403))
    assert row["error"] == "forbidden"
    assert row["status_code"] == 403


def test_plain_failure_has_no_status(db, monkeypatch):
    row = _dispatch_raising(db, monkeypatch, FetchError("connection reset"))
    assert row["error"] == "no source succeeded"
    assert "status_code" not in row
