"""Crypto daily price source (data-layer side of `multi-asset-trading`)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

MANIFEST = (
    Path(__file__).resolve().parents[1]
    / "fd_open_data_mcp"
    / "datasources"
    / "yfinance_crypto.yaml"
)


def test_manifest_loads_and_declares_the_daily_command():
    from fd_open_data_protocol.loader import load_catalog

    m = load_catalog(str(MANIFEST))
    assert m.name == "yfinance"
    fn = next(f for f in m.functions if f.command == "download_daily")
    assert fn.frequency == "daily"
    assert {c.name for c in fn.columns} >= {"Open", "High", "Low", "Close", "Volume"}
    assert {h.concept for h in m.concepts} == {
        "CRYPTO_OPEN", "CRYPTO_HIGH", "CRYPTO_LOW", "CRYPTO_PRICE", "CRYPTO_VOLUME"
    }
    assert {e.code for e in m.entity_definitions} == {"BTC", "ETH"}


def test_adapter_builds_a_one_day_inclusive_window():
    from fd_open_data_mcp.adapters import adapter_for

    adapter = adapter_for("yfinance", "download_daily")
    assert adapter is not None
    params = adapter.build_params(None, "BTC-USD", "2026-08-14", None)
    assert params["tickers"] == "BTC-USD"
    assert params["start"] == "2026-08-14"
    assert params["end"] == "2026-08-15"  # Yahoo's end is exclusive
    assert params["interval"] == "1d"


def test_adapter_extracts_from_a_plain_frame():
    from fd_open_data_mcp.adapters import adapter_for

    adapter = adapter_for("yfinance", "download_daily")
    df = pd.DataFrame(
        {"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [10]},
        index=pd.to_datetime(["2026-08-14"]),
    )
    assert adapter.extract_value(df, "Close", "2026-08-14") == 1.5
    assert adapter.extract_value(df, "High", "2026-08-14") == 2.0
    assert adapter.extract_value(df, "Close", "2026-08-13") is None


def test_adapter_extracts_from_yfinance_multiindex_columns():
    from fd_open_data_mcp.adapters import adapter_for

    adapter = adapter_for("yfinance", "download_daily")
    cols = pd.MultiIndex.from_product([["Open", "Close"], ["BTC-USD"]])
    df = pd.DataFrame([[1.0, 2.0]], index=pd.to_datetime(["2026-08-14"]), columns=cols)
    assert adapter.extract_value(df, "Close", "2026-08-14") == 2.0


def test_adapter_extracts_a_multiindex_series_for_read_range():
    """read_range calls extract_series on a range download; yfinance's
    MultiIndex (Price, Ticker) columns used to collapse it to {} and the range
    read wrote nothing."""
    from fd_open_data_mcp.adapters import adapter_for

    adapter = adapter_for("yfinance", "download_daily")
    cols = pd.MultiIndex.from_product([["Open", "Close"], ["BTC-USD"]])
    df = pd.DataFrame(
        [[1.0, 1.5], [2.0, 2.5], [3.0, float("nan")]],
        index=pd.to_datetime(["2026-12-22", "2026-12-23", "2026-12-24"]),
        columns=cols,
    )
    out = adapter.extract_series(df, "Close", "2026-12-23", "2026-12-25")
    assert out == {"2026-12-23": 2.5}  # range-filtered, NaN dropped, date-keyed


def test_registry_carries_the_crypto_source():
    from fd_open_data_mcp.price_sources import load_registry

    reg = load_registry()
    decl = reg.get("crypto_yfinance_daily")
    assert decl.access.kind == "fd_open_data_ontology"
    assert decl.preferred_for == ("price.crypto.daily",)
    assert decl.instrument_types == ("crypto",)
    # 落库 source_used 是 ontology 源名 yfinance；水位探针按 db_source 过滤，
    # 少了这一钉：54 天 BTC/ETH 已入库，矩阵仍报 no_data。
    assert decl.db_source == "yfinance"
