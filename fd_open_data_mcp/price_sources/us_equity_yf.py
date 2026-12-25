"""美股日线（yfinance ``download_daily``，**必须走海外出口** FD_YF_PROXY）。

背景（2026-12-25）：``us_polygon_daily`` 停更在 2026-08-14、要 polygon key；
直连 Yahoo 403。经 windows-laptop 的 Clash 出口（ssh 隧道 ``FD_YF_PROXY``）后
``yf.download`` 可拿到完整日线，于是新增这一口径：

* 注册表 key：``us_equity_yfinance_daily``（``preferred_for: [price.us_equity.daily]``）；
* 落库 ``source_used='yfinance'``（= ontology 源名，声明里 ``db_source: yfinance``）；
* 概念/实体：与前向兼容——``entity_type='stock'`` 概念族与 A 股共用
  （price.open/high/low/close/volume），实体 code 是美股 ticker（AAPL 等），
  价格单位 USD。
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Callable, Sequence

from fd_open_data_mcp.price_sources.equity_sina import import_equity_daily
from fd_open_data_mcp.price_sources.index_seed import SeedReport

US_SOURCE_ID = "us_equity_yfinance_daily"
US_DB_SOURCE = "yfinance"
DEFAULT_US_CODES = ("AAPL", "MSFT", "NVDA", "AMZN", "GOOGL")

#: yfinance 列名 -> 行字段
_FIELDS = {"Open": "open", "High": "high", "Low": "low", "Close": "close", "Volume": "volume"}
_US_UNITS = {
    "price.open": "USD",
    "price.close": "USD",
    "price.high": "USD",
    "price.low": "USD",
    "price.volume": "shares",
}


class UsEquityFetchError(RuntimeError):
    """yfinance 美股日线抓取失败（无代理/被墙/空数据）。"""


def normalize_us_symbol(raw: str) -> str:
    return str(raw or "").strip().upper()


def fetch_us_daily(
    code: str,
    *,
    start: str,
    end: str,
    timeout: float = 20.0,
    download: Callable[[dict], Any] | None = None,
) -> list[dict[str, Any]]:
    """抓一只美股在 ``[start, end)`` 的日线，转成行列表（空结果抛 UsEquityFetchError）。"""
    from fd_open_data_mcp.adapters import adapter_for

    adapter = adapter_for("yfinance", "download_daily")
    if adapter is None:
        raise UsEquityFetchError("yfinance download_daily adapter is not registered")
    params = adapter.build_params(None, code, start, None)
    params["end"] = end
    params["timeout"] = int(timeout)
    if download is None:
        from fd_open_data_mcp.fetch.runner import run_yfinance

        download = lambda p: run_yfinance("download_daily", p)  # noqa: E731
    try:
        df = download(params)
    except Exception as exc:  # noqa: BLE001 - yfinance/curl_cffi 的失败统一归口
        raise UsEquityFetchError(f"yfinance {code} failed: {type(exc).__name__}: {exc}") from exc
    if df is None or getattr(df, "empty", True):
        raise UsEquityFetchError(f"yfinance {code} returned no rows ({start}..{end})")

    series = {col: adapter.extract_series(df, col, start, end) for col in _FIELDS}
    dates = sorted({d for s in series.values() for d in s})
    if not dates:
        raise UsEquityFetchError(f"yfinance {code} frame had no usable OHLCV cells")
    rows: list[dict[str, Any]] = []
    for d in dates:
        row: dict[str, Any] = {"symbol": code, "date": d}
        for col, field in _FIELDS.items():
            v = series[col].get(d)
            if v is not None:
                row[field] = v
        rows.append(row)
    return rows


def import_us_daily(
    s, rows: Sequence[dict[str, Any]], *, dry_run: bool = False
) -> SeedReport:
    return import_equity_daily(
        s,
        rows,
        entity_type="stock",
        source_id=US_DB_SOURCE,
        dry_run=dry_run,
        normalize=normalize_us_symbol,
        units=_US_UNITS,
    )


def ingest_us_equity(
    s,
    codes: Sequence[str] | None = None,
    *,
    days: int = 400,
    start: str | None = None,
    end: str | None = None,
    timeout: float = 20.0,
    dry_run: bool = False,
    download: Callable[[dict], Any] | None = None,
    today: dt.date | None = None,
) -> dict:
    """抓 ``codes`` 的美股日线并落库；返回 {state, source_id, fetches, import, watermark}。"""
    from fd_open_data_mcp.price_sources.watermark import derive_watermark

    day = today or dt.date.today()
    bare_codes = tuple(dict.fromkeys(normalize_us_symbol(c) for c in (codes or DEFAULT_US_CODES)))
    start = start or (day - dt.timedelta(days=days)).isoformat()
    end = end or (day + dt.timedelta(days=1)).isoformat()  # yfinance 的 end 是排他

    fetches: list[dict[str, Any]] = []
    all_rows: list[dict[str, Any]] = []
    failed = 0
    for code in bare_codes:
        try:
            rows = fetch_us_daily(code, start=start, end=end, timeout=timeout, download=download)
        except UsEquityFetchError as exc:
            failed += 1
            fetches.append({"code": code, "ok": False, "error": str(exc)})
            continue
        fetches.append({
            "code": code, "ok": True, "rows": len(rows),
            "first_date": rows[0]["date"], "last_date": rows[-1]["date"],
        })
        all_rows.extend(rows)

    if failed and not all_rows:
        return {"state": "fetch_failed", "source_id": US_SOURCE_ID, "dry_run": dry_run,
                "fetches": fetches, "import": None, "watermark": None}

    report = import_us_daily(s, all_rows, dry_run=dry_run)
    mark: dict | None = None
    if not dry_run:
        mark = derive_watermark(
            s,
            source_id=US_DB_SOURCE,
            entity_type="stock",
            concept_codes=("price.close",),
            reference_basket=bare_codes,
            today=day,
        ).to_dict()
    return {
        "state": "ok" if failed == 0 else "partial",
        "source_id": US_SOURCE_ID,
        "dry_run": dry_run,
        "fetches": fetches,
        "import": report.to_dict(),
        "watermark": mark,
    }


__all__ = [
    "DEFAULT_US_CODES",
    "US_DB_SOURCE",
    "US_SOURCE_ID",
    "UsEquityFetchError",
    "fetch_us_daily",
    "import_us_daily",
    "ingest_us_equity",
    "normalize_us_symbol",
]