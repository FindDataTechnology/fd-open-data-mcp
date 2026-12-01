"""Ontology-based price request layer (internal trading read path)."""

from __future__ import annotations

from decimal import Decimal

from fd_open_data_mcp.market_data.request import (
    OntologyPriceService,
    PriceQuery,
    pivot_bars,
)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def mappings(self):
        return self

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, entities, concepts, rows):
        self._entities = entities
        self._concepts = concepts
        self._rows = rows

    def execute(self, stmt, params=None):
        sql = str(stmt)
        if "from entities" in sql:
            return _Result(self._entities)
        if "from concepts" in sql:
            return _Result(self._concepts)
        if "semantic_observations_all" in sql:
            return _Result(self._rows)
        return _Result([])


def _session(rows):
    return FakeSession(
        entities=[{"id": 52, "code": "AAPL", "name_en": "Apple"}],
        concepts=[{"id": 403, "code": "price.close"},
                  {"id": 404, "code": "price.open"}],
        rows=rows,
    )


def test_pivot_bars_requires_a_close():
    rows = [
        {"date": "2026-08-14", "concept_id": 403, "value": 225},
        {"date": "2026-08-14", "concept_id": 404, "value": 222},
        {"date": "2026-08-15", "concept_id": 404, "value": 223},  # no close
    ]
    bars = pivot_bars(rows, {403: "price.close", 404: "price.open"})
    assert len(bars) == 1
    assert bars[0]["close"] == 225
    assert bars[0]["open"] == 222
    assert bars[0]["high"] == 225  # collapses to close
    assert bars[0]["volume"] == 0


def test_service_reads_deprecated_price_rows():
    rows = [
        {"date": "2026-08-13", "concept_id": 403, "value": 222,
         "source_used": "polygon"},
        {"date": "2026-08-14", "concept_id": 403, "value": 225,
         "source_used": "polygon"},
    ]
    out = OntologyPriceService(_session(rows)).series(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14")
    )
    assert out["count"] == 2
    assert out["source_used"] == "polygon"
    assert out["bars"][-1]["close"] == 225
    assert out["degraded"] is False


def test_service_picks_one_source_by_default():
    rows = [
        {"date": "2026-08-13", "concept_id": 403, "value": 222, "source_used": "polygon"},
        {"date": "2026-08-14", "concept_id": 403, "value": 225, "source_used": "polygon"},
        {"date": "2026-08-14", "concept_id": 403, "value": 1.69, "source_used": "akshare"},
    ]
    out = OntologyPriceService(_session(rows)).series(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14")
    )
    assert out["source_used"] == "polygon"
    assert all(b["close"] == 225 or b["close"] == 222 for b in out["bars"])


def test_explicit_source_override():
    rows = [
        {"date": "2026-08-14", "concept_id": 403, "value": 1.69, "source_used": "akshare"},
    ]
    out = OntologyPriceService(_session(rows)).series(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14", prefer_source="akshare")
    )
    assert out["source_used"] == "akshare"
    assert out["bars"][0]["close"] == 1.69


def test_unknown_entity_is_an_explicit_error():
    session = FakeSession(entities=[], concepts=[], rows=[])
    out = OntologyPriceService(session).series(
        PriceQuery("stock", "NOPE", "2026-08-01", "2026-08-14")
    )
    assert out["error"] == "unknown_entity"
    assert out["bars"] == []


def test_no_rows_is_an_empty_series_not_a_fake_price():
    out = OntologyPriceService(_session([])).series(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14")
    )
    assert out["bars"] == []
    assert out["count"] == 0
