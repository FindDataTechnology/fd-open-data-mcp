"""写入路径单位闸（enforce-observation-unit-consistency）。

概念在注册表声明了 ``concepts.unit``，但 ``cache.py`` 过去把适配器给的 unit 当自由
文本照写：同概念 ``price.close`` 在 polygon 是 ``currency_usd``、在 http 是 NULL，
单位在写入时被丢。本闸：声明非空时，空单位 MUST 补成声明值、异单位 MUST 拒写。

三条负例（旧码会红的形态）：
  ① 写 unit=None 而 concept.unit='currency_usd' → 旧码落 NULL，新码落 currency_usd；
  ② 写 unit='%' 而 concept.unit='currency_usd' → 旧码照写，新码抛 ObservationUnitMismatch；
  ③ 跨源异单位判据对 polygon=currency_usd / http=NULL 的那对 MUST 红。
"""
from __future__ import annotations

import pytest

from fd_open_data_mcp.errors import ObservationUnitMismatch
from fd_open_data_mcp.fetch.cache import (
    write_cache,
    write_cache_range,
    write_cache_range_new_only,
)
from fd_open_data_mcp.models import Concept, SemanticObservation

T, EID = "stock", 1


@pytest.fixture
def price_close(session) -> int:
    c = Concept(code="price.close", entity_type=T, frequency="daily",
                unit="currency_usd", verified=True)
    session.add(c)
    session.commit()
    return c.id


def test_null_unit_is_backfilled_from_declared(session, price_close):
    """负例①：unit=None 必须落成声明值，不能是 NULL。"""
    obs = write_cache(session, price_close, T, EID, "2026-01-01",
                      "100.0", None, "polygon")
    assert obs.unit == "currency_usd"


def test_blank_unit_is_backfilled_from_declared(session, price_close):
    """空串/空白与 NULL 同义：都不算源声明了单位。"""
    for unit in ("", "   "):
        obs = write_cache(session, price_close, T, EID + hash(unit) % 100,
                          "2026-01-01", "100.0", unit, "polygon")
        assert obs.unit == "currency_usd"


def test_mismatched_unit_is_rejected(session, price_close):
    """负例②：异单位必须 fail-closed，不落库。"""
    with pytest.raises(ObservationUnitMismatch) as ei:
        write_cache(session, price_close, T, EID, "2026-01-01",
                    "100.0", "%", "http")
    assert ei.value.source == "http"
    assert ei.value.concept_id == price_close
    assert ei.value.unit == "%"
    assert ei.value.declared == "currency_usd"
    assert session.query(SemanticObservation).count() == 0, "拒写不得落库"


def test_range_write_backfills_and_rejects(session, price_close):
    write_cache_range(session, price_close, T, EID,
                      {"2026-01-01": 100.0, "2026-01-02": 101.0}, None, "polygon")
    rows = session.query(SemanticObservation).all()
    assert [r.unit for r in rows] == ["currency_usd", "currency_usd"]
    with pytest.raises(ObservationUnitMismatch):
        write_cache_range(session, price_close, T, EID + 1,
                          {"2026-01-01": 100.0}, "%", "http")


def test_new_only_write_backfills_and_rejects(session, price_close):
    write_cache_range_new_only(session, price_close, T, EID,
                               {"2026-01-01": 100.0}, None, "polygon")
    assert session.query(SemanticObservation).one().unit == "currency_usd"
    with pytest.raises(ObservationUnitMismatch):
        write_cache_range_new_only(session, price_close, T, EID + 1,
                                   {"2026-01-01": 100.0}, "%", "http")


def test_undeclared_concept_keeps_unit_unchanged(session):
    """概念未声明单位时不臆造：原样保留，空仍是空。"""
    c = Concept(code="price.open", entity_type=T, frequency="daily",
                unit=None, verified=True)
    session.add(c)
    session.commit()
    obs = write_cache(session, c.id, T, EID, "2026-01-01",
                      "100.0", None, "polygon")
    assert obs.unit is None
