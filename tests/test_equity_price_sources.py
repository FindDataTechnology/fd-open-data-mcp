"""A 股个股 / 场内基金（新浪 K 线）与美股（yfinance）价格源。

要点：
1. 身份按 ``(entity_type, code)`` 分：同样 6 位码在 stock / fund / index 不是同一个东西；
2. 落库 ``source_used`` 钉死：A 股个股 ``astock_sina_daily``、场内基金 ``fund_sina_daily``、
   美股 ``yfinance``（= 声明里的 ``db_source``），与历史行（astock_daily / akshare / polygon）
   不混读；
3. 重复导幂等、坏数据不写。
"""
from __future__ import annotations

import datetime as dt
import json

import pandas as pd
import pytest

from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
from fd_open_data_mcp.price_sources import (
    FUND_SOURCE_ID,
    STOCK_SOURCE_ID,
    US_DB_SOURCE,
    US_SOURCE_ID,
    SinaEquityError,
    UsEquityFetchError,
    fetch_sina_equity_daily,
    fetch_us_daily,
    ingest_sina_equity,
    ingest_us_equity,
    load_registry,
    normalize_equity_symbol,
    normalize_us_symbol,
    sina_equity_symbol,
)


# ------------------------------------------------------------------ sina equity


def test_exchange_mapping_separates_stock_and_fund():
    assert sina_equity_symbol("600000", "stock") == "sh600000"
    assert sina_equity_symbol("000001", "stock") == "sz000001"
    assert sina_equity_symbol("300750", "stock") == "sz300750"
    assert sina_equity_symbol("510300", "fund") == "sh510300"
    assert sina_equity_symbol("159915", "fund") == "sz159915"
    assert normalize_equity_symbol("600000.SH") == "600000"
    with pytest.raises(SinaEquityError):
        normalize_equity_symbol("AAPL")
    # 基金前缀只认 5(sh)/1(sz)；拿 6 开头的个股当基金会拒绝，不静默错配
    with pytest.raises(SinaEquityError):
        sina_equity_symbol("600000", "fund")
    with pytest.raises(SinaEquityError):
        sina_equity_symbol("510300", "stock")


def _payload(days, closes):
    return json.dumps(
        [
            {"day": d, "open": "10.00", "high": "10.50", "low": "9.90", "close": c, "volume": "1000"}
            for d, c in zip(days, closes)
        ]
    )


def _fake_http(table):
    def getter(url, timeout):
        sym = url.split("symbol=")[1].split("&")[0]
        return table[sym]
    return getter


def test_fetch_rejects_non_json_payload():
    with pytest.raises(SinaEquityError):
        fetch_sina_equity_daily(
            "600000", entity_type="stock", http_get=lambda url, timeout: "<html>busy</html>"
        )


def test_ingest_stock_rows_derives_fresh_watermark_and_is_idempotent(session):
    table = {
        "sh600000": _payload(["2026-12-24", "2026-12-25"], ["10.86", "10.90"]),
        "sh600036": _payload(["2026-12-24", "2026-12-25"], ["38.10", "38.20"]),
    }
    out = ingest_sina_equity(
        session, "stock", codes=["600000", "600036"], http_get=_fake_http(table),
        today=dt.date(2026, 12, 25),
    )
    assert out["state"] == "ok"
    assert out["source_id"] == STOCK_SOURCE_ID
    # 2 codes × 2 days × 5 fields = 20
    assert out["import"]["observations_written"] == 20
    assert out["watermark"]["status"] == "ok"
    assert out["watermark"]["as_of"] == "2026-12-25"

    again = ingest_sina_equity(
        session, "stock", codes=["600000", "600036"], http_get=_fake_http(table),
        today=dt.date(2026, 12, 25),
    )
    assert again["import"]["observations_written"] == 0
    assert again["import"]["observations_existing"] == 20

    # 身份：stock 实体 + source_used=astock_sina_daily；且不污染 index/fund 同码实体
    assert session.query(Entity).filter(Entity.entity_type == "stock").count() == 2
    assert session.query(Entity).filter(Entity.entity_type == "index").count() == 0
    assert (
        session.query(SemanticObservation)
        .filter(SemanticObservation.source_used == STOCK_SOURCE_ID)
        .filter(SemanticObservation.entity_type == "stock")
        .count()
        == 20
    )
    concept = (
        session.query(Concept)
        .filter(Concept.code == "price.close", Concept.entity_type == "stock")
        .one()
    )
    assert concept.unit == "CNY"


def test_ingest_fund_rows_use_fund_entity_and_fund_source(session):
    table = {"sh510300": _payload(["2026-12-24"], ["4.003"])}
    out = ingest_sina_equity(
        session, "fund", codes=["510300"], http_get=_fake_http(table),
        today=dt.date(2026, 12, 25),
    )
    assert out["state"] == "ok"
    assert out["source_id"] == FUND_SOURCE_ID
    assert out["import"]["observations_written"] == 5
    assert out["watermark"]["status"] == "ok"
    assert out["watermark"]["as_of"] == "2026-12-24"
    ent = session.query(Entity).filter(Entity.entity_type == "fund").one()
    assert ent.code == "510300"
    # fund 概念族是独立的（不与 stock 共用 concept 行）
    assert session.query(Concept).filter(Concept.entity_type == "stock").count() == 0


def test_ingest_partial_failure_and_total_failure(session):
    good = {"sh600000": _payload(["2026-12-24"], ["10.86"])}

    def flaky(url, timeout):
        if "600036" in url:
            raise SinaEquityError("boom")
        sym = url.split("symbol=")[1].split("&")[0]
        return good[sym]

    out = ingest_sina_equity(
        session, "stock", codes=["600000", "600036"], http_get=flaky,
        today=dt.date(2026, 12, 25),
    )
    assert out["state"] == "partial"
    assert out["import"]["observations_written"] == 5

    def dead(url, timeout):
        raise SinaEquityError("network down")

    failed = ingest_sina_equity(
        session, "stock", codes=["600585"], http_get=dead, today=dt.date(2026, 12, 25)
    )
    assert failed["state"] == "fetch_failed"
    assert failed["import"] is None and failed["watermark"] is None


def test_stock_and_fund_families_point_to_the_new_sources():
    reg = load_registry()
    stock = reg.resolve_for_family("price.stock.daily")
    assert stock.source_id == STOCK_SOURCE_ID
    assert stock.access.kind == "sina_kline"
    assert stock.license_state == "provisional"
    assert stock.watermark_probe.entity_type == "stock"
    fund = reg.resolve_for_family("price.fund.daily")
    assert fund.source_id == FUND_SOURCE_ID
    assert fund.watermark_probe.entity_type == "fund"


# ------------------------------------------------------------------ us equity


def _us_frame(days, closes):
    cols = pd.MultiIndex.from_product([["Open", "High", "Low", "Close", "Volume"], ["AAPL"]])
    data = [[c - 0.5, c + 0.5, c - 1.0, c, 1000 + i] for i, c in enumerate(closes)]
    return pd.DataFrame(data, index=pd.to_datetime(days), columns=cols)


def test_fetch_us_daily_flattens_multiindex_frame_and_overrides_window():
    seen = {}

    def fake_download(params):
        seen.update(params)
        return _us_frame(["2026-12-24", "2026-12-25"], [220.5, 221.0])

    rows = fetch_us_daily(
        "aapl", start="2026-12-01", end="2026-12-26", download=fake_download
    )
    assert seen["tickers"] == "aapl"
    assert seen["start"] == "2026-12-01" and seen["end"] == "2026-12-26"
    assert [r["date"] for r in rows] == ["2026-12-24", "2026-12-25"]
    assert rows[0]["close"] == 220.5 and rows[0]["volume"] == 1000.0


def test_fetch_us_daily_empty_or_error_raises():
    with pytest.raises(UsEquityFetchError):
        fetch_us_daily("AAPL", start="2026-12-01", end="2026-12-26",
                       download=lambda p: pd.DataFrame())
    with pytest.raises(UsEquityFetchError):
        fetch_us_daily("AAPL", start="2026-12-01", end="2026-12-26",
                       download=lambda p: (_ for _ in ()).throw(RuntimeError("403")))


def test_ingest_us_equity_writes_yfinance_source_in_usd(session):
    def fake_download(params):
        return _us_frame(["2026-12-24", "2026-12-25"], [220.5, 221.0])

    out = ingest_us_equity(
        session, codes=["AAPL"], today=dt.date(2026, 12, 25),
        download=fake_download,
    )
    assert out["state"] == "ok"
    assert out["source_id"] == US_SOURCE_ID
    # 2 days × 5 fields
    assert out["import"]["observations_written"] == 10
    assert out["watermark"]["status"] == "ok"
    assert out["watermark"]["as_of"] == "2026-12-25"

    ent = session.query(Entity).filter(Entity.entity_type == "stock").one()
    assert ent.code == "AAPL"  # normalize 成大写
    obs = session.query(SemanticObservation).filter_by(source_used=US_DB_SOURCE).all()
    assert len(obs) == 10
    assert all(o.entity_type == "stock" for o in obs)
    close = (
        session.query(SemanticObservation)
        .join(Concept, Concept.id == SemanticObservation.concept_id)
        .filter(Concept.code == "price.close", Concept.entity_type == "stock")
        .first()
    )
    assert close is not None and close.unit == "USD"


def test_us_source_declaration_and_normalize():
    reg = load_registry()
    decl = reg.resolve_for_family("price.us_equity.daily")
    assert decl.source_id == US_SOURCE_ID
    assert decl.db_source == US_DB_SOURCE
    assert decl.preferred_for == ("price.us_equity.daily",)
    assert reg.get("us_polygon_daily").preferred_for == ()
    assert normalize_us_symbol(" nvda ") == "NVDA"