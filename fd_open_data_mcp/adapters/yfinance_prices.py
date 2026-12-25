"""yfinance price-history adapters.

Change `multi-asset-trading` (data layer side). The runner already supports a
new command without touching `yf` itself; this adapter teaches the dispatch how
to build a **daily** window and how to pull one (date, column) value out of the
DataFrame `yfinance.download` returns — including the MultiIndex columns that a
single ticker also carries in modern yfinance.

Only the mechanics live here. The source, concepts and entity identifiers are
declared in `datasources/yfinance_crypto.yaml`; the price-source registry entry
is `crypto_yfinance_daily`.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any, Optional

from . import register

#: Columns the manifest declares, in the casing yfinance emits.
_PRICE_COLUMNS = ("Open", "High", "Low", "Close", "Volume")


def _as_date(value: object) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, datetime):  # covers pandas.Timestamp
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _flat_columns(df: Any) -> dict[str, Any]:
    """Map a case-insensitive column name to its actual column key.

    yfinance returns ``MultiIndex`` columns ``(Price, Ticker)`` even for one
    ticker; the *last* level is the price field.
    """
    columns = getattr(df, "columns", None)
    if columns is None:
        return {}
    out: dict[str, Any] = {}
    known = {c.lower() for c in _PRICE_COLUMNS}
    for col in columns:
        parts = col if isinstance(col, tuple) else (col,)
        for part in parts:
            key = str(part).strip().lower()
            if key in known and key not in out:
                out[key] = col
    return out


class YFinanceDownloadDailyAdapter:
    """One-day windows over ``yfinance.download`` (end is exclusive)."""

    def build_params(self, fn, identifier: str, date_str: str, binding=None) -> dict:
        start = _as_date(date_str) or date.today()
        end = start + timedelta(days=1)
        return {
            "tickers": identifier,
            "start": start.isoformat(),
            "end": end.isoformat(),
            "interval": "1d",
            "progress": False,
            "auto_adjust": False,
            "timeout": 20,
        }

    def call(self, command: str, params: dict) -> Any:
        import yfinance as yf  # lazy; requires the `data` extra

        return yf.download(**params)

    def extract_value(
        self,
        result: Any,
        column_name: str,
        date_str: str,
        identifier: Optional[str] = None,
    ) -> Any:
        if result is None or getattr(result, "empty", True):
            return None
        wanted = _as_date(date_str)
        if wanted is None:
            return None
        col = _flat_columns(result).get(column_name.strip().lower())
        if col is None:
            return None
        try:
            for idx, row in result.iterrows():
                if _as_date(idx) != wanted:
                    continue
                value = row[col]
                if value is None:
                    return None
                try:
                    import pandas as pd

                    if pd.isna(value):
                        return None
                except Exception:  # noqa: BLE001 - NaN checks are best-effort
                    pass
                return float(value)
        except Exception:  # noqa: BLE001 - a malformed frame is a gap
            return None
        return None

    def extract_series(self, result: Any, column_name: str, start: str, end: str) -> dict:
        """Pull every ``(date, column_name)`` cell with ``start <= date <= end``.

        Batch form of ``extract_value`` used by ``read_range``. Needs its own
        method because modern yfinance returns MultiIndex ``(Price, Ticker)``
        columns even for one ticker: the generic extractor in
        ``fetch.dispatch`` does ``result[column_name]`` (a DataFrame there, not
        a Series) and drops the whole range. ``_flat_columns`` resolves the
        price field to the real tuple key first.
        """
        if result is None or getattr(result, "empty", True):
            return {}
        col = _flat_columns(result).get(column_name.strip().lower())
        if col is None:
            return {}
        try:
            import pandas as pd
        except Exception:  # noqa: BLE001 - NaN checks are best-effort
            pd = None
        out: dict[str, float] = {}
        try:
            values = result[col].tolist()
            for idx, value in zip(result.index.tolist(), values):
                day = _as_date(idx)
                if day is None:
                    continue
                key = day.isoformat()
                if not (start <= key <= end) or value is None:
                    continue
                if pd is not None and pd.isna(value):
                    continue
                out[key] = float(value)
        except Exception:  # noqa: BLE001 - a malformed frame is a gap
            return {}
        return out


def register_all() -> None:
    """Register all built-in yfinance adapters (idempotent).

    Called at import time below; also callable from tests to re-populate the
    registry after a ``_REGISTRY.clear()`` (mirrors akshare.register_all).
    """
    register("yfinance", "download_daily", YFinanceDownloadDailyAdapter())


register("yfinance", "download_daily", YFinanceDownloadDailyAdapter())
