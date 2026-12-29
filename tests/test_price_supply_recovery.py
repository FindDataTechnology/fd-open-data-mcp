"""price-supply-recovery: 指数日线换新浪上游 + 覆盖与新鲜度矩阵（一工具）。

两条要守住的判断：

1. **换上游＝换 source_id，不原地改历史**：``price.index.daily`` 的首选源从零观测的
   ``index-seed`` 移到 ``index_sina_daily``；旧声明与旧 id 仍在册、仍可解析。
2. **读不到 ≠ 没有**：水位读不到 → ``is_stale=None``（判不出，不写 False，也不写
   True）；零观测 → ``is_stale=True``（真陈旧）。零行数据不能被冒充成"新鲜"。
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json

import pytest

from fd_open_data_mcp.annotations import TOOL_ANNOTATIONS
from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
from fd_open_data_mcp.price_sources import (
    DEFAULT_STALE_AFTER_TRADING_DAYS,
    SinaIndexError,
    build_supply_matrix,
    business_days_between,
    fetch_sina_index_daily,
    ingest_index_sina,
    load_registry,
    parse_sina_kline,
    required_attribution,
    resolve_for_family,
    sina_symbol,
    staleness,
    unreachable_watermarks,
)
from fd_open_data_mcp.price_sources.index_sina import (
    DEFAULT_BENCHMARK_CODES,
    DEFAULT_SOURCE_ID,
    kline_url,
)
from fd_open_data_mcp.price_sources.supply_matrix import SCHEMA


# --------------------------------------------------------------- declarations


def test_index_family_preferred_source_switches_to_sina_without_rewriting_seed():
    reg = load_registry()
    decl = resolve_for_family("price.index.daily")
    assert decl.source_id == "index_sina_daily"
    assert decl.access.kind == "sina_kline"
    assert decl.adjustment == "not_applicable"  # 指数不复权是显式声明，不是留空
    assert decl.license_state == "provisional"
    assert decl.deliverable is False
    assert decl.preferred_for == ("price.index.daily",)
    # 旧种子通道还在册：声明没被删、身份没被改，只是不再首选
    seed = reg.get("index-seed")
    assert seed.preferred_for == ()
    assert seed.license_state == "provisional"
    # provisional 源对外引用必须带来源与"待替换"声明
    assert required_attribution(reg, "index_sina_daily") is not None
    # 基准篮与 index-seed 同一组 4 条
    assert decl.watermark_probe.reference_basket == DEFAULT_BENCHMARK_CODES


def test_every_registered_source_still_claims_enough_and_families_resolve():
    reg = load_registry()
    for fam in reg.price_families:
        assert resolve_for_family(fam).source_id  # 每族都有唯一首选源


# --------------------------------------------------------------- sina parsing


def test_sina_symbol_maps_exchange_prefix():
    assert sina_symbol("000300") == "sh000300"
    assert sina_symbol("000300.SS") == "sh000300"
    assert sina_symbol("399001") == "sz399001"
    assert sina_symbol("399001.SZ") == "sz399001"
    assert sina_symbol("000001") == "sh000001"
    assert kline_url("sh000300", datalen=5).endswith("symbol=sh000300&scale=240&ma=no&datalen=5")


def test_parse_sina_kline_sorts_and_rejects_without_fabricating():
    payload = [
        {"day": "2026-12-25", "open": "3900.1", "high": "3910", "low": "3890",
         "close": "3902.8", "volume": "12940137400"},
        {"day": "2026-12-24", "open": "3880", "high": "3905", "low": "3870",
         "close": "3899.5", "volume": ""},
        {"day": "not-a-date", "open": "1", "close": "2"},
        {"day": "2026-12-23", "open": "3800", "high": "3810"},  # 缺 close
        "garbage",
    ]
    rows, rejected = parse_sina_kline(payload, code="000300")
    assert [r["date"] for r in rows] == ["2026-12-24", "2026-12-25"]
    assert rows[0]["symbol"] == "000300"
    # 空 volume 不落字段（没有 ≠ 是零）
    assert "volume" not in rows[0]
    assert rows[1]["close"] == "3902.8"
    assert len(rejected) == 3
    reasons = " ".join(str(r["reason"]) for r in rejected)
    assert "day" in reasons and "close" in reasons and "object" in reasons


def test_parse_sina_kline_refuses_non_list_payload():
    with pytest.raises(SinaIndexError, match="not a JSON array"):
        parse_sina_kline({"error": "rate limited"}, code="000300")


def test_fetch_raises_on_non_json_body():
    with pytest.raises(SinaIndexError, match="not JSON"):
        fetch_sina_index_daily("000300", http_get=lambda url, timeout: "<html>busy</html>")


# --------------------------------------------------------------- ingest


def _fake_payload(code: str, closes: list[str]) -> str:
    days = ["2026-12-24", "2026-12-25"][: len(closes)]
    return json.dumps(
        [
            {"day": d, "open": "100", "high": "110", "low": "90", "close": c, "volume": "1000"}
            for d, c in zip(days, closes)
        ]
    )


def _fake_http(codes=DEFAULT_BENCHMARK_CODES):
    table = {sina_symbol(c): _fake_payload(c, ["1000", "1010"]) for c in codes}

    def getter(url, timeout):
        sym = url.split("symbol=")[1].split("&")[0]
        return table[sym]

    return getter


def test_ingest_writes_rows_and_derives_a_live_watermark(session):
    out = ingest_index_sina(session, http_get=_fake_http(), today=dt.date(2026, 12, 25))
    assert out["state"] == "ok"
    assert out["source_id"] == DEFAULT_SOURCE_ID
    # 4 codes × 2 days × 5 fields (open/high/low/close/volume) = 40 行
    assert out["import"]["observations_written"] == 40
    assert out["import"]["rejected_count"] == 0
    assert out["watermark"]["status"] == "ok"
    assert out["watermark"]["as_of"] == "2026-12-25"

    # 幂等：重跑不新增
    again = ingest_index_sina(session, http_get=_fake_http(), today=dt.date(2026, 12, 25))
    assert again["import"]["observations_written"] == 0
    assert again["import"]["observations_existing"] == 40

    # 落库身份：index 实体 + source_used=index_sina_daily，且不碰股票同码实体
    rows = (
        session.query(SemanticObservation)
        .filter(SemanticObservation.source_used == DEFAULT_SOURCE_ID)
        .filter(SemanticObservation.entity_type == "index")
        .all()
    )
    assert len(rows) == 40
    assert session.query(Entity).filter(Entity.entity_type == "index").count() == 4


def test_ingest_partial_failure_is_reported_not_silently_truncated(session):
    good = _fake_http(DEFAULT_BENCHMARK_CODES[1:])

    def flaky(url, timeout):
        if "symbol=sh000300" in url:
            raise SinaIndexError("HTTP 503")
        return good(url, timeout)

    out = ingest_index_sina(session, http_get=flaky, today=dt.date(2026, 12, 25))
    assert out["state"] == "partial"
    failed = [f for f in out["fetches"] if not f["ok"]]
    assert [f["code"] for f in failed] == ["000300"]
    assert "HTTP 503" in failed[0]["error"]
    # 其余 3 条照常入库：3 × 2 × 5 = 30
    assert out["import"]["observations_written"] == 30
    assert out["watermark"]["as_of"] == "2026-12-25"


def test_ingest_all_failed_returns_fetch_failed_and_writes_nothing(session):
    def dead(url, timeout):
        raise SinaIndexError("connection refused")

    out = ingest_index_sina(session, http_get=dead, today=dt.date(2026, 12, 25))
    assert out["state"] == "fetch_failed"
    assert out["import"] is None and out["watermark"] is None
    assert session.query(SemanticObservation).count() == 0


# --------------------------------------------------------------- staleness


def test_business_days_between_weekends_and_weekdays():
    # 周五 → 下周一：只数周一 = 1
    assert business_days_between("2026-12-18", dt.date(2026, 12, 21)) == 1
    # 周五 → 同一天：0
    assert business_days_between("2026-12-18", dt.date(2026, 12, 18)) == 0
    # 未来日期（时钟漂移）不产生负滞后
    assert business_days_between("2026-12-28", dt.date(2026, 12, 25)) == 0
    # 2026-12-10 → 2026-12-25: 11 个工作日
    assert business_days_between("2026-12-10", dt.date(2026, 12, 25)) == 11
    # 跨两周整：周一 12-07 → 周一 12-21 = 10 个工作日
    assert business_days_between("2026-12-07", dt.date(2026, 12, 21)) == 10


def test_staleness_never_turns_unreadable_into_fresh_or_stale():
    today = dt.date(2026, 12, 25)
    unk = staleness(status="unreachable", as_of=None, today=today)
    assert unk == {
        "lag_trading_days": None,
        "is_stale": None,
        "stale_reason": "watermark_unreachable",
    }
    empty = staleness(status="no_data", as_of=None, today=today)
    assert empty["is_stale"] is True and empty["stale_reason"] == "no_data"
    fresh = staleness(status="ok", as_of="2026-12-24", today=today)
    assert fresh["is_stale"] is False and fresh["lag_trading_days"] == 1
    stale = staleness(status="ok", as_of="2026-12-18", today=today, max_lag_days=2)
    assert stale["is_stale"] is True and stale["lag_trading_days"] == 5
    assert stale["stale_reason"] == "lag_exceeds_threshold"


# --------------------------------------------------------------- matrix


def _seed_index_close(session, code: str, date: str, value: str, source: str):
    concept = session.query(Concept).filter_by(code="price.close", entity_type="index").first()
    if concept is None:
        concept = Concept(
            code="price.close", entity_type="index", frequency="daily", unit="point"
        )
        session.add(concept)
        session.flush()
    entity = session.query(Entity).filter_by(entity_type="index", code=code).first()
    if entity is None:
        entity = Entity(entity_type="index", code=code, name_zh=f"{code} index")
        session.add(entity)
        session.flush()
    session.add(
        SemanticObservation(
            concept_id=concept.id, entity_type="index", entity_id=entity.id,
            date=date, granularity="day", value=value, source_used=source,
        )
    )
    session.commit()


def test_matrix_marks_fresh_stale_and_no_data_per_source(session):
    _seed_index_close(session, "000300", "2026-12-24", "3902.8", DEFAULT_SOURCE_ID)
    out = build_supply_matrix(session, today=dt.date(2026, 12, 25))
    assert out["schema"] == SCHEMA
    assert out["state"] == "ok"
    assert out["calendar"] == "weekday_approximation"
    assert out["stale_after_trading_days"] == DEFAULT_STALE_AFTER_TRADING_DAYS

    by_id = {r["source_id"]: r for r in out["sources"]}
    assert set(by_id) == set(load_registry().ids())

    sina = by_id["index_sina_daily"]
    assert sina["watermark"]["as_of"] == "2026-12-24"
    assert sina["is_stale"] is False and sina["lag_trading_days"] == 1
    assert sina["is_preferred"] is True
    assert sina["license_state"] == "provisional" and sina["deliverable"] is False
    assert sina["instrument_types"] == ["index"]
    assert sina["access_kind"] == "sina_kline"

    for zero in ("index-seed", "crypto_yfinance_daily", "us_polygon_daily"):
        row = by_id[zero]
        assert row["watermark"]["status"] == "no_data"
        assert row["is_stale"] is True and row["stale_reason"] == "no_data"
        assert row["lag_trading_days"] is None

    fams = {f["family"]: f for f in out["families"]}
    assert fams["price.index.daily"]["preferred_source"] == "index_sina_daily"
    assert fams["price.index.daily"]["is_stale"] is False
    assert fams["price.stock.daily"]["preferred_source"] == "astock_sina_daily"
    assert fams["price.stock.daily"]["is_stale"] is True
    assert out["summary"]["sources"] == len(by_id)
    assert out["summary"]["fresh"] == 1
    assert out["summary"]["families_fresh"] == 1


def test_matrix_with_unreachable_store_reports_unknown_not_fresh():
    reg = load_registry()
    marks = unreachable_watermarks(reg, "connection to server timed out")
    out = build_supply_matrix(None, registry=reg, today=dt.date(2026, 12, 25), marks=marks)
    assert out["state"] == "partial"
    assert all(r["watermark"]["status"] == "unreachable" for r in out["sources"])
    assert all(r["is_stale"] is None for r in out["sources"])
    assert all(r["stale_reason"] == "watermark_unreachable" for r in out["sources"])
    assert out["summary"]["unknown"] == out["summary"]["sources"]
    assert out["summary"]["fresh"] == 0
    assert all(f["is_stale"] is None for f in out["families"])
    with pytest.raises(ValueError):
        build_supply_matrix(None, registry=reg)


def test_matrix_threshold_is_configurable(session):
    _seed_index_close(session, "000300", "2026-12-18", "3890", DEFAULT_SOURCE_ID)
    tight = build_supply_matrix(session, today=dt.date(2026, 12, 25), stale_after_trading_days=2)
    loose = build_supply_matrix(session, today=dt.date(2026, 12, 25), stale_after_trading_days=10)
    assert {r["source_id"]: r["is_stale"] for r in tight["sources"]}["index_sina_daily"] is True
    assert {r["source_id"]: r["is_stale"] for r in loose["sources"]}["index_sina_daily"] is False


# --------------------------------------------------------------- MCP tool


def _unwrap(result):
    sc = getattr(result, "structured_content", None)
    if sc is not None:
        return sc.get("result", sc)
    if isinstance(result, tuple):
        return result[1]
    return getattr(result, "data", result)


def test_tool_is_registered_and_annotated_read_only():
    from _tool_support import server_face

    with server_face("ops") as srv:
        names = {t.name for t in asyncio.run(srv.mcp.list_tools())}
    assert "price_supply_matrix" in names
    hints = TOOL_ANNOTATIONS["price_supply_matrix"]
    assert hints["readOnlyHint"] is True and hints["destructiveHint"] is False


def test_tool_returns_the_matrix_from_the_live_session(session):
    from _tool_support import server_face

    _seed_index_close(session, "000300", dt.date.today().isoformat(), "3902.8", DEFAULT_SOURCE_ID)
    with server_face("ops") as srv:
        payload = _unwrap(asyncio.run(srv.mcp.call_tool(
            "price_supply_matrix", {"stale_after_trading_days": 2})))
    assert payload["schema"] == SCHEMA
    by_id = {r["source_id"]: r for r in payload["sources"]}
    assert by_id["index_sina_daily"]["watermark"]["status"] == "ok"
    assert by_id["index_sina_daily"]["is_stale"] is False