"""price_sources.refresh：五族刷新的分发与失败隔离。"""
from __future__ import annotations

import datetime as dt


def test_refresh_all_covers_five_families_and_isolates_failures(monkeypatch, session):
    from fd_open_data_mcp.price_sources import refresh

    seen = []

    def fake_refresh_family(s, family, registry, **kw):
        seen.append(family)
        if family == "price.crypto.daily":
            raise RuntimeError("boom")
        return {"family": family, "outcome": "ok", "source_id": family}

    monkeypatch.setattr(refresh, "refresh_family", fake_refresh_family)
    report = refresh.refresh_all(session, today=dt.date(2026, 12, 25))
    assert seen == list(refresh.PRICE_FAMILIES)
    assert set(report["families"]) == set(refresh.PRICE_FAMILIES)
    stock = report["families"]["price.stock.daily"]
    assert stock["handler_outcome"] == "ok"
    # 空 sqlite 库里没有观测 → 矩阵判 stale：outcome 以矩阵为准，不拿处理函数的"跑了"冒充"新鲜"
    assert stock["outcome"] == "stale" and stock["is_stale"] is True
    assert report["families"]["price.crypto.daily"]["outcome"] == "error"
    assert "boom" in report["families"]["price.crypto.daily"]["detail"]
    assert "summary" in report and "families_stale" in report["summary"]


def test_refresh_only_subset(monkeypatch, session):
    from fd_open_data_mcp.price_sources import refresh

    monkeypatch.setattr(
        refresh, "refresh_family",
        lambda s, family, registry, **kw: {"family": family, "outcome": "ok"},
    )
    report = refresh.refresh_all(
        session, families=["price.fund.daily"], today=dt.date(2026, 12, 25)
    )
    assert list(report["families"]) == ["price.fund.daily"]


def test_crypto_refresh_without_entities_is_no_data(session):
    from fd_open_data_mcp.price_sources.refresh import _refresh_crypto

    out = _refresh_crypto(session, dt.date(2026, 12, 25), 14)
    assert out["outcome"] == "no_data"
    assert out["source_id"] == "crypto_yfinance_daily"


def test_sina_family_dispatches_by_entity_type(monkeypatch, session):
    from fd_open_data_mcp.price_sources import refresh
    from fd_open_data_mcp.price_sources.declarations import load_registry

    calls = []
    monkeypatch.setattr(
        refresh, "_refresh_sina",
        lambda s, etype, day: calls.append(etype) or {"outcome": "ok", "source_id": "x"},
    )
    reg = load_registry()
    for fam, etype in (
        ("price.stock.daily", "stock"),
        ("price.fund.daily", "fund"),
        ("price.index.daily", "index"),
    ):
        out = refresh.refresh_family(session, fam, reg, today=dt.date(2026, 12, 25))
        assert out["outcome"] == "ok" and out["family"] == fam
    assert calls == ["stock", "fund", "index"]