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


def test_http_acquirer_parses_yahoo(monkeypatch):
    from fd_open_data_mcp.market_data.request import HttpPriceAcquirer

    acq = HttpPriceAcquirer("http://proxy")
    monkeypatch.setattr(acq, "_get", lambda url: {
        "chart": {"result": [{
            "timestamp": [1786665600],
            "indicators": {"quote": [{"open": [306.0], "high": [307.49],
                                      "low": [304.3], "close": [305.93],
                                      "volume": [28229375]}]},
        }]}
    })
    out = acq.acquire(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14"),
        [1, 2], 52, {1: "price.close", 2: "price.open"},
    )
    assert out is not None and out.rows
    by_code = {r["concept_id"]: r["value"] for r in out.rows}
    assert by_code[1] == 305.93
    assert by_code[2] == 306.0


def test_http_acquirer_parses_coingecko(monkeypatch):
    from fd_open_data_mcp.market_data.request import HttpPriceAcquirer

    acq = HttpPriceAcquirer("http://proxy")
    calls = []

    def fake_get(url):
        calls.append(url)
        if "yahoo" in url:
            return None
        return {"prices": [[1786665600000, 60000.0]]}

    monkeypatch.setattr(acq, "_get", fake_get)
    out = acq.acquire(
        PriceQuery("crypto", "BTC", "2026-08-01", "2026-08-14"),
        [7], 73, {7: "CRYPTO_PRICE"},
    )
    assert out is not None and out.rows
    assert out.rows[0]["value"] == 60000.0


def test_http_acquirer_is_first_when_configured(monkeypatch):
    import os
    from fd_open_data_mcp.market_data.request import HttpPriceAcquirer, OntologyPriceService
    from fd_open_data_mcp.market_data import request as req

    acq = HttpPriceAcquirer("http://proxy")
    monkeypatch.setattr(acq, "_get", lambda url: {
        "chart": {"result": [{
            "timestamp": [1786665600],
            "indicators": {"quote": [{"close": [225.0]}]},
        }]}
    })
    monkeypatch.setenv("FD_PRICE_PROXY", "http://proxy")
    monkeypatch.setattr(req, "HttpPriceAcquirer", lambda _url, _session=None: acq)
    out = OntologyPriceService(_session([])).series(
        PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14")
    )
    assert out["bars"] and out["bars"][-1]["close"] == 225.0


def test_cold_symbol_backfills_once_then_serves_stored(monkeypatch):
    from fd_open_data_mcp.market_data.request import HttpPriceAcquirer

    stored: list[dict] = []
    fetches: list[PriceQuery] = []

    def fake_fetch(query, concept_ids, code_by_id):
        fetches.append(query)
        return [{"date": "2026-08-14", "concept_id": 1, "value": 305.9,
                 "source_used": "http"}]

    acq = HttpPriceAcquirer("http://proxy", session=object())
    monkeypatch.setattr(acq, "_fetch", fake_fetch)
    monkeypatch.setattr(
        acq, "_load_stored",
        lambda q, cids, eid: [r for r in stored
                              if q.start <= r["date"] <= q.end and r["concept_id"] in cids],
    )

    def fake_persist(rows, query, entity_id):
        stored.extend(rows)

    monkeypatch.setattr(acq, "_persist", fake_persist)
    q = PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14")
    first = acq.acquire(q, [1], 52)
    second = HttpPriceAcquirer("http://proxy", session=object())
    second._fetch = fake_fetch
    second._load_stored = acq._load_stored
    second._persist = fake_persist
    got = second.acquire(q, [1], 52)

    assert first.rows == got.rows
    assert len(stored) == 1          # one row landed, not one per request
    assert len(fetches) == 1         # second request issued no upstream call


def test_stored_tail_short_of_window_triggers_a_gap_fetch(monkeypatch):
    """A stored window that stops before the requested end must not freeze the series."""
    from fd_open_data_mcp.market_data.request import HttpPriceAcquirer

    stored = [{"date": "2026-08-13", "concept_id": 1, "value": 220, "source_used": "http"}]
    fetches = []

    def fake_fetch(query, concept_ids, code_by_id):
        fetches.append(query)
        return [{"date": "2026-08-14", "concept_id": 1, "value": 225, "source_used": "http"}]

    acq = HttpPriceAcquirer("http://proxy", session=object())
    monkeypatch.setattr(acq, "_fetch", fake_fetch)
    monkeypatch.setattr(acq, "_load_stored",
                        lambda q, c, e: [r for r in stored if q.start <= r["date"] <= q.end])
    monkeypatch.setattr(acq, "_persist", lambda rows, q, e: stored.extend(rows))

    out = acq.acquire(PriceQuery("stock", "AAPL", "2026-08-01", "2026-08-14"), [1], 52)
    assert [r["date"] for r in out.rows] == ["2026-08-13", "2026-08-14"]
    assert fetches  # the missing tail was requested
    assert len(stored) == 2  # new tail persisted, existing row untouched
