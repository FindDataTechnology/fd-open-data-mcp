"""Ontology-based market-data request layer.

Change `multi-asset-trading` (data layer). Callers ask in ontology terms —
``entity_type + code + concept codes + window`` — and get a price series back.
**How** the data is obtained is behind ``Acquirer``; the request layer never
knows whether a point came from stored rows, an on-demand fetch, or a future
provider.

Why this exists
---------------
``read_series`` is the public ontology read face: it refuses deprecated
concepts. The stored price family (``price.*``) is deprecated for that face by
the 2026-10-07 policy, so the trading domain could not read real US/crypto
prices through the service at all. This layer is the internal read path: it
resolves by ontology identity, allows deprecated **price** concepts for internal
consumption, and keeps acquisition pluggable.

One series, one source
----------------------
A window can hold rows from several ``source_used`` values (e.g. ``polygon`` and
``akshare``). Mixing them silently changes the price world. The default policy
picks the source with the most rows in the window and reads only that source;
``prefer_source`` overrides it explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol, Sequence

#: Concept codes a price series is assembled from. CLOSE is required.
_OHLCV = ("price.open", "price.high", "price.low", "price.close", "price.volume",
          "trading_volume", "CRYPTO_OPEN", "CRYPTO_HIGH", "CRYPTO_LOW",
          "CRYPTO_PRICE", "CRYPTO_VOLUME")


@dataclass(frozen=True)
class PriceQuery:
    entity_type: str
    code: str
    start: str
    end: str
    concepts: tuple[str, ...] = ()
    prefer_source: str = ""


@dataclass
class Acquired:
    rows: list[dict[str, Any]] = field(default_factory=list)
    source_used: str = ""
    degraded: bool = False
    reason: str = ""


class Acquirer(Protocol):
    """Where a series comes from. Implementations must not change the contract."""

    name: str

    def acquire(
        self,
        query: PriceQuery,
        concept_ids: Sequence[int],
        entity_id: int,
        code_by_id: dict[int, str] | None = None,
    ) -> Acquired | None: ...


class StoredPriceAcquirer:
    """Read already-landed rows (any source, deprecated price concepts allowed)."""

    name = "stored"

    def __init__(self, session: Any) -> None:
        self._session = session

    def acquire(
        self, query: PriceQuery,
        concept_ids: Sequence[int],
        entity_id: int,
        code_by_id: dict[int, str] | None = None,
    ) -> Acquired | None:
        from sqlalchemy import text

        rows = self._session.execute(
            text(
                "select date, concept_id, value, source_used "
                "from semantic_observations_all "
                "where entity_id = :eid and entity_type = :etype "
                "and concept_id = any(:cids) "
                "and date >= :start and date <= :end "
                "order by date asc"
            ),
            {
                "eid": entity_id,
                "etype": query.entity_type,
                "cids": list(concept_ids),
                "start": query.start,
                "end": query.end,
            },
        ).mappings().all()
        rows = [dict(r) for r in rows]
        if not rows:
            return Acquired(rows=[], reason="no stored rows in window")
        counts: dict[str, int] = {}
        for r in rows:
            src = str(r.get("source_used") or "")
            counts[src] = counts.get(src, 0) + 1
        if query.prefer_source:
            source = query.prefer_source
        else:
            source = max(counts, key=counts.get)
        kept = [r for r in rows if str(r.get("source_used") or "") == source]
        return Acquired(rows=kept, source_used=source)


class FetchAcquirer:
    """Ask the layer's own gap-fill path, if this deployment has fetchers.

    The serving image is deliberately base-only; there is no fetcher installed.
    A fetch attempt that cannot run is a *degradation with a reason*, never an
    exception and never a fabricated point.
    """

    name = "fetch"

    def __init__(self, session: Any) -> None:
        self._session = session

    def acquire(
        self, query: PriceQuery,
        concept_ids: Sequence[int],
        entity_id: int,
        code_by_id: dict[int, str] | None = None,
    ) -> Acquired | None:
        try:
            from fd_open_data_mcp.fetch.gapfill import fill_gaps
        except Exception as exc:  # noqa: BLE001
            return Acquired(degraded=True, reason=f"fetch unavailable: {exc}")
        try:
            out = fill_gaps(
                self._session, list(concept_ids)[0], query.entity_type,
                entity_id, query.start, query.end,
            )
        except Exception as exc:  # noqa: BLE001 - a fetch failure is a gap
            return Acquired(degraded=True, reason=f"fetch failed: {exc}")
        points = out.get("points") if isinstance(out, dict) else None
        rows = [
            {"date": p.get("date"), "value": p.get("value"),
             "source_used": p.get("source_used") or "fetch"}
            for p in (points or [])
        ]
        return Acquired(rows=rows, source_used="fetch", degraded=bool(out.get("gaps")))


class HttpPriceAcquirer:
    """Fetch daily OHLCV from a public market API through an egress proxy.

    The serving image has no upstream fetchers, and the workspace's mihomo pool
    is the sanctioned egress for blocked sources (Yahoo/Binance/CoinGecko).
    Configuration is a proxy URL only; which upstream serves US vs crypto is a
    property of this acquirer, not of the request layer.
    """

    name = "http"

    _TTL_SECONDS = 300.0

    def __init__(self, proxy_url: str, session: Any = None) -> None:
        self._proxy = proxy_url
        # With a session, fetched rows are persisted insert-only and served from
        # storage next time — the upstream is asked once per symbol/window, not
        # once per process lifetime.
        self._session = session
        self._cache: dict[tuple, tuple[float, list[dict]]] = {}

    @property
    def enabled(self) -> bool:
        return bool(self._proxy)

    def acquire(self, query, concept_ids, entity_id, code_by_id=None):
        import time as _time

        key = (query.entity_type, query.code, query.start, query.end)
        cached = self._cache.get(key)
        if cached and _time.time() - cached[0] < self._TTL_SECONDS:
            rows = cached[1]
        else:
            rows = self._load_stored(query, concept_ids, entity_id)
            # A stored window that stops short of the requested edges is a
            # *partial* window (the tail arrived after the first backfill, or the
            # request spans beyond it). Serving it as-is freezes the series at
            # the first fetch — measured 2026-12-02: BTC quotes stuck at 11-21
            # while the upstream had 12-01. Ask upstream for the missing tail;
            # insert-only persistence keeps history intact.
            if not rows or max(str(r["date"]) for r in rows) < query.end:
                fetched = self._fetch(query, concept_ids, code_by_id or {})
                if fetched is None:
                    if not rows:
                        return Acquired(degraded=True, reason="http upstream unavailable")
                else:
                    self._persist(fetched, query, entity_id)
                    # Union, so a partial fetch still returns the stored history.
                    merged = {(str(r["date"]), int(r["concept_id"])): r for r in rows}
                    merged.update({(str(r["date"]), int(r["concept_id"])): r
                                   for r in fetched})
                    rows = sorted(merged.values(), key=lambda r: str(r["date"]))
            self._cache[key] = (_time.time(), rows)
        if not rows:
            return Acquired(rows=[], reason="no rows from http upstream")
        return Acquired(rows=rows, source_used="http")

    def _load_stored(self, query, concept_ids, entity_id) -> list[dict]:
        if self._session is None:
            return []
        from sqlalchemy import text

        rows = self._session.execute(
            text(
                "select date, concept_id, value, source_used "
                "from semantic_observations_all "
                "where entity_id = :eid and entity_type = :etype "
                "and concept_id = any(:cids) and source_used = 'http' "
                "and date >= :start and date <= :end "
                "order by date asc"
            ),
            {"eid": entity_id, "etype": query.entity_type,
             "cids": list(concept_ids), "start": query.start, "end": query.end},
        ).mappings().all()
        return [dict(r) for r in rows]

    def _persist(self, rows: list[dict], query, entity_id: int) -> None:
        """Insert-only: a stored price is a frozen fact, never a rewrite."""
        if self._session is None:
            return
        from ..fetch.cache import write_cache_range_new_only

        by_concept: dict[int, dict[str, Any]] = {}
        for r in rows:
            by_concept.setdefault(int(r["concept_id"]), {})[str(r["date"])] = r["value"]
        for concept_id, values in by_concept.items():
            try:
                write_cache_range_new_only(
                    self._session, concept_id, query.entity_type, entity_id,
                    values, None, "http",
                )
            except Exception:  # noqa: BLE001 - a cache write must not break the read
                self._session.rollback()

    def _fetch(self, query, concept_ids, code_by_id):
        import json
        from datetime import datetime, timezone

        code = query.code.upper()
        if query.entity_type == "crypto":
            symbol = f"{code}-USD"
            urls = [
                f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
                f"?period1={_epoch(query.start)}&period2={_epoch(query.end, end=True)}&interval=1d",
                f"https://api.coingecko.com/api/v3/coins/{_coingecko_id(code)}/market_chart"
                f"/range?vs_currency=usd&from={_epoch(query.start)}&to={_epoch(query.end, end=True)}",
            ]
        elif query.entity_type == "stock" and code.isalpha() and len(code) <= 5:
            urls = [
                f"https://query1.finance.yahoo.com/v8/finance/chart/{code}"
                f"?period1={_epoch(query.start)}&period2={_epoch(query.end, end=True)}&interval=1d"
            ]
        else:
            return None

        by_field = {
            _field_for(code_by_id.get(cid, "")): cid for cid in concept_ids
            if _field_for(code_by_id.get(cid, "")) is not None
        }
        for url in urls:
            bars = self._get_yahoo(url) or self._get_coingecko(url)
            if not bars:
                continue
            rows: list[dict] = []
            for d, ohlcv in bars:
                for field, cid in by_field.items():
                    value = ohlcv.get(field)
                    if value is None:
                        continue
                    rows.append({"date": d, "concept_id": cid, "value": value,
                                 "source_used": "http"})
            if rows:
                return rows
        return []

    def _get(self, url: str) -> dict | None:
        """Stdlib HTTP (no extra dependency in the serving image)."""
        import json
        import urllib.request

        handlers = []
        if self._proxy:
            handlers.append(
                urllib.request.ProxyHandler({"http": self._proxy, "https": self._proxy})
            )
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        try:
            with opener.open(req, timeout=15) as resp:
                if resp.status != 200:
                    return None
                return json.loads(resp.read().decode())
        except Exception:  # noqa: BLE001 - an upstream failure is a gap
            return None

    def _get_yahoo(self, url: str):
        from datetime import datetime, timezone

        if "finance.yahoo.com" not in url:
            return None
        data = self._get(url)
        try:
            result = (data or {}).get("chart", {}).get("result") or []
            if not result:
                return None
            r0 = result[0]
            ts = r0.get("timestamp") or []
            quote = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
            out = []
            for i, t in enumerate(ts):
                d = datetime.fromtimestamp(int(t), tz=timezone.utc).date().isoformat()
                def val(name):
                    arr = quote.get(name) or []
                    return arr[i] if i < len(arr) else None
                ohlcv = {"open": val("open"), "high": val("high"), "low": val("low"),
                         "close": val("close"), "volume": val("volume")}
                if ohlcv["close"] is None:
                    continue
                out.append((d, ohlcv))
            return out
        except Exception:  # noqa: BLE001
            return None

    def _get_coingecko(self, url: str):
        from datetime import datetime, timezone

        if "coingecko.com" not in url:
            return None
        data = self._get(url)
        try:
            prices = (data or {}).get("prices") or []
            out = []
            for ts, price in prices:
                d = datetime.fromtimestamp(ts / 1000, tz=timezone.utc).date().isoformat()
                out.append((d, {"close": price}))
            return out
        except Exception:  # noqa: BLE001
            return None


def _epoch(value: str, *, end: bool = False) -> int:
    from datetime import datetime, timezone

    try:
        d = datetime.fromisoformat(str(value)[:10]).replace(tzinfo=timezone.utc)
        return int(d.timestamp()) + (86400 if end else 0)
    except ValueError:
        return 0


def _coingecko_id(code: str) -> str:
    return {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana", "BNB": "binancecoin",
            "XRP": "ripple", "USDT": "tether"}.get(code, code.lower())


class OntologyPriceService:
    """Resolve ontology identities, run acquirers in order, pivot to bars."""

    def __init__(self, session: Any, acquirers: Sequence[Acquirer] | None = None) -> None:
        self._session = session
        if acquirers is not None:
            self._acquirers = list(acquirers)
        else:
            import os

            http = HttpPriceAcquirer(os.environ.get("FD_PRICE_PROXY", ""), session)
            # A configured egress proxy means fresh public data should win over
            # the (possibly frozen) stored rows.
            self._acquirers = ([http] if http.enabled else []) + [
                StoredPriceAcquirer(session),
                FetchAcquirer(session),
            ]

    def series(self, query: PriceQuery) -> dict[str, Any]:
        entity = self._resolve_entity(query.entity_type, query.code)
        if entity is None:
            return {
                "entity_type": query.entity_type, "code": query.code,
                "bars": [], "error": "unknown_entity",
            }
        codes = query.concepts or _OHLCV
        concept_ids, code_by_id = self._resolve_concepts(query.entity_type, codes)
        if not concept_ids:
            return {
                "entity_type": query.entity_type, "code": query.code,
                "bars": [], "error": "unknown_concept",
            }

        acquired = Acquired(rows=[], reason="no acquirer produced rows")
        for acquirer in self._acquirers:
            result = acquirer.acquire(query, concept_ids, int(entity["id"]), code_by_id)
            if result is not None and result.rows:
                acquired = result
                break
            if result is not None and result.degraded:
                acquired = result

        bars = pivot_bars(acquired.rows, code_by_id)
        return {
            "entity_type": query.entity_type,
            "code": query.code,
            "entity_id": int(entity["id"]),
            "start": query.start,
            "end": query.end,
            "source_used": acquired.source_used,
            "degraded": acquired.degraded,
            "reason": acquired.reason or None,
            "count": len(bars),
            "bars": bars,
        }

    # ---- resolution ----

    def _resolve_entity(self, entity_type: str, code: str) -> dict | None:
        from sqlalchemy import text

        row = self._session.execute(
            text(
                "select id, code, name_en, name_zh from entities "
                "where entity_type = :t and code = :c order by id asc limit 1"
            ),
            {"t": entity_type, "c": code},
        ).mappings().first()
        return dict(row) if row else None

    def _resolve_concepts(
        self, entity_type: str, codes: Sequence[str]
    ) -> tuple[list[int], dict[int, str]]:
        """All ids for the requested codes, including deprecated price concepts.

        Deprecation is a *public-face* policy. This internal trading read is the
        documented exception: the stored price rows are exactly what it needs.
        """
        from sqlalchemy import text

        rows = self._session.execute(
            text(
                "select id, code from concepts "
                "where entity_type = any(:types) and code = any(:codes) "
                "order by id asc"
            ),
            {"types": [entity_type, "symbol"], "codes": list(codes)},
        ).mappings().all()
        ids: list[int] = []
        by_id: dict[int, str] = {}
        for r in rows:
            ids.append(int(r["id"]))
            by_id[int(r["id"])] = str(r["code"])
        return ids, by_id


def pivot_bars(rows: Sequence[dict], code_by_id: dict[int, str]) -> list[dict]:
    """Pivot observation rows into OHLCV bars keyed by date.

    Only dates with a close emit a bar. Missing open/high/low collapse to the
    close (the daily price family is often close-only); volume is absent unless
    a volume concept was present. Never invents a row for a date with no data.
    """
    by_date: dict[str, dict[str, Decimal]] = {}
    for row in rows:
        code = code_by_id.get(int(row.get("concept_id", 0)))
        if code is None or row.get("value") is None or not row.get("date"):
            continue
        field_name = _field_for(code)
        if field_name is None:
            continue
        try:
            value = Decimal(str(row["value"]))
        except Exception:  # noqa: BLE001
            continue
        by_date.setdefault(str(row["date"])[:10], {})[field_name] = value

    bars: list[dict] = []
    for d in sorted(by_date):
        values = by_date[d]
        close = values.get("close")
        if close is None:
            continue
        bars.append(
            {
                "date": d,
                "open": float(values.get("open", close)),
                "high": float(values.get("high", close)),
                "low": float(values.get("low", close)),
                "close": float(close),
                "volume": float(values.get("volume", 0)),
            }
        )
    return bars


def _field_for(concept_code: str) -> str | None:
    return {
        "price.open": "open", "CRYPTO_OPEN": "open",
        "price.high": "high", "CRYPTO_HIGH": "high",
        "price.low": "low", "CRYPTO_LOW": "low",
        "price.close": "close", "CRYPTO_PRICE": "close",
        "price.volume": "volume", "trading_volume": "volume",
        "CRYPTO_VOLUME": "volume",
    }.get(concept_code)
