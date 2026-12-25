"""A 股个股 / 场内基金的日线通道（新浪 K 线 JSON，免 key，只读）。

与 ``index_sina`` 同源同协议（``CN_MarketDataService.getKLineData``，scale=240），
但**身份必须按 entity_type 分开**：同一个 6 位码在 stock / fund / index 三类实体里
不是同一个东西（000001 既是平安银行也是上证综指），所以概念族
（``price.*`` 的 stock / fund 两套）与实体都要各自建，水位探针按
``(entity_type, code)`` 查。

两条纪律与 index 通道一致：
1. 换上游 = 换 source_id：``astock_sina_daily`` / ``fund_sina_daily`` 是新口径，
   不改写 astock_daily / fund_akshare 的历史行与声明（它们只是不再首选）；
2. 不编数：坏行进 ``rejected``，没有值的格子不落行；重复导入幂等
   （``ON CONFLICT DO NOTHING``）。

复权：新浪 K 线是**不复权**成交价 → ``adjustment=none``（基金原样即 so）；
个股先前复权口径是 astock_daily 的 qfq（锚点 2026-10-07 政策冻结），本口径是
增量新口径，**不与 qfq 历史混读**。
"""
from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from fd_open_data_mcp.models import Concept, Entity, SemanticObservation
from fd_open_data_mcp.price_sources.index_seed import (
    SeedReport,
    SeedRowError,
    _parse_date,
    _parse_value,
)
from fd_open_data_mcp.price_sources.index_sina import kline_url, parse_sina_kline
from fd_open_data_mcp.semantic.dates import obs_month_of

#: field -> (concept code, unit)。个股与基金都是人民币成交价；量是股/份。
EQUITY_CONCEPT_MAP: dict[str, tuple[str, str]] = {
    "open": ("price.open", "CNY"),
    "close": ("price.close", "CNY"),
    "high": ("price.high", "CNY"),
    "low": ("price.low", "CNY"),
    "volume": ("price.volume", "shares"),
}

#: 与 astock_daily 声明同一组大盘参照篮（水位下界）。
DEFAULT_STOCK_CODES = ("600000", "600036", "600585", "600900", "601318")
#: 与 fund_akshare 声明同一组宽基 ETF：沪深300 / 上证50 / 创业板。
DEFAULT_FUND_CODES = ("510300", "510050", "159915")

STOCK_SOURCE_ID = "astock_sina_daily"
FUND_SOURCE_ID = "fund_sina_daily"

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) fd-open-data-mcp/sina-equity"

HttpGet = Callable[[str, float], str]


class SinaEquityError(RuntimeError):
    """新浪 K 线通道失败（网络、非 200、非 JSON、形状不对）。"""


@dataclass(frozen=True)
class SinaEquityFetch:
    code: str
    entity_type: str
    sina_symbol: str
    url: str
    rows: tuple[dict[str, str], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "entity_type": self.entity_type,
            "sina_symbol": self.sina_symbol,
            "url": self.url,
            "rows": len(self.rows),
            "rejected": len(self.rejected),
            "first_date": self.rows[0]["date"] if self.rows else None,
            "last_date": self.rows[-1]["date"] if self.rows else None,
        }


def default_source_id(entity_type: str) -> str:
    if entity_type == "stock":
        return STOCK_SOURCE_ID
    if entity_type == "fund":
        return FUND_SOURCE_ID
    raise SinaEquityError(f"unsupported entity_type for sina equity: {entity_type!r}")


def default_codes(entity_type: str) -> tuple[str, ...]:
    if entity_type == "stock":
        return DEFAULT_STOCK_CODES
    if entity_type == "fund":
        return DEFAULT_FUND_CODES
    raise SinaEquityError(f"unsupported entity_type for sina equity: {entity_type!r}")


def normalize_equity_symbol(raw: str) -> str:
    """``600000`` / ``600000.SH`` -> 裸六位码。身份由 (entity_type, code) 决定。"""
    text = str(raw or "").strip()
    bare = text.split(".")[0]
    if len(bare) != 6 or not bare.isdigit():
        raise SinaEquityError(f"symbol {raw!r} is not a 6-digit A-share code")
    return bare


def sina_equity_symbol(code: str, entity_type: str) -> str:
    """裸码 -> 新浪 symbol：股票 6->sh / 0,3->sz / 4,8->bj；基金 5->sh / 1->sz。"""
    bare = normalize_equity_symbol(code)
    if entity_type == "stock":
        if bare[0] == "6":
            return "sh" + bare
        if bare[0] in ("0", "3"):
            return "sz" + bare
        if bare[0] in ("4", "8"):
            return "bj" + bare
    elif entity_type == "fund":
        if bare[0] == "5":
            return "sh" + bare
        if bare[0] == "1":
            return "sz" + bare
    raise SinaEquityError(f"no sina exchange mapping for {entity_type} {bare!r}")


def _default_http_get(url: str, timeout: float) -> str:
    import requests

    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": _UA})
    except Exception as exc:  # noqa: BLE001 - 网络层失败统一归口
        raise SinaEquityError(f"GET {url} failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise SinaEquityError(f"GET {url} returned HTTP {resp.status_code}")
    return resp.text


def fetch_sina_equity_daily(
    code: str,
    *,
    entity_type: str,
    datalen: int = 1023,
    timeout: float = 15.0,
    http_get: HttpGet | None = None,
) -> SinaEquityFetch:
    """抓一只股票/基金的不复权日线并解析。任何失败都抛 :class:`SinaEquityError`。"""
    bare = normalize_equity_symbol(code)
    sym = sina_equity_symbol(bare, entity_type)
    url = kline_url(sym, datalen=datalen)
    getter = http_get or _default_http_get
    text = getter(url, timeout)
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise SinaEquityError(
            f"sina kline response for {bare!r} is not JSON: {str(text)[:80]!r}"
        ) from exc
    rows, rejected = parse_sina_kline(payload, code=bare)
    return SinaEquityFetch(
        code=bare, entity_type=entity_type, sina_symbol=sym, url=url,
        rows=rows, rejected=rejected,
    )


def ensure_equity_concepts(
    s: Session, entity_type: str, *, dry_run: bool = False
) -> tuple[dict[str, int], list[str]]:
    """幂等注册 ``entity_type`` 的 price.* 概念族。返回 ({field: concept_id}, created)。"""
    codes = {code for code, _ in EQUITY_CONCEPT_MAP.values()}
    existing = s.execute(
        select(Concept.id, Concept.code).where(
            Concept.code.in_(list(codes)),
            Concept.entity_type == entity_type,
            Concept.deprecated.is_(False),
        )
    ).all()
    by_code: dict[str, int] = {}
    for cid, code in sorted(existing, key=lambda r: r[0]):
        by_code.setdefault(code, cid)

    created: list[str] = []
    units = {code: unit for code, unit in EQUITY_CONCEPT_MAP.values()}
    placeholders = {code: -(i + 1) for i, code in enumerate(sorted(codes))}
    for code in sorted(codes):
        if code in by_code:
            continue
        if dry_run:
            by_code[code] = placeholders[code]
            created.append(code)
            continue
        c = Concept(
            code=code,
            entity_type=entity_type,
            frequency="daily",
            unit=units[code],
            name_en=f"{code} ({entity_type})",
            name_zh=code,
        )
        s.add(c)
        s.flush()
        by_code[code] = c.id
        created.append(code)
    field_of = {f: by_code.get(code) for f, (code, _u) in EQUITY_CONCEPT_MAP.items()}
    return {k: v for k, v in field_of.items() if v is not None}, created


def ensure_equity_entity(
    s: Session, entity_type: str, code: str, *,
    name_zh: str | None = None, dry_run: bool = False,
) -> tuple[int, bool]:
    """按 ``(entity_type, code)`` 取或建实体。返回 ``(entity_id, created)``。"""
    row = s.execute(
        select(Entity.id).where(Entity.entity_type == entity_type, Entity.code == code)
    ).scalar()
    if row:
        return int(row), False
    if dry_run:
        return -1, True
    e = Entity(entity_type=entity_type, code=code, name_zh=name_zh or code)
    s.add(e)
    s.flush()
    return int(e.id), True


def import_equity_daily(
    s: Session,
    rows: Sequence[Mapping[str, Any]],
    *,
    entity_type: str,
    source_id: str,
    dry_run: bool = False,
    normalize: Callable[[str], str] = normalize_equity_symbol,
    units: Mapping[str, str] | None = None,
) -> SeedReport:
    """把日线行写入 semantic_observations（幂等 ON CONFLICT DO NOTHING）。

    行字段：``date``（必填）、``symbol``（必填）、``open/close/high/low/volume`` 子集。
    没有值的字段不落行；任一行不合法进 ``rejected``，不中断整批。
    """
    report = SeedReport(source_id=source_id, dry_run=dry_run)
    fields, created_concepts = ensure_equity_concepts(s, entity_type, dry_run=dry_run)
    report.concepts_created = tuple(created_concepts)
    if "close" not in fields:
        raise SeedRowError("equity concept family incomplete (missing close); refusing to import")

    unit_of = dict(units) if units is not None else {
        code: unit for code, unit in EQUITY_CONCEPT_MAP.values()
    }
    created_entities: set[str] = set()
    new_obs: list[SemanticObservation] = []

    for idx, row in enumerate(rows, start=1):
        report.rows_in += 1
        try:
            code = normalize(str(row.get("symbol", "")))
            date = _parse_date(row.get("date"))
        except (SinaEquityError, SeedRowError) as exc:
            report.rejected.append({"row": idx, "reason": str(exc), "raw": dict(row)})
            continue
        eid, created = ensure_equity_entity(
            s, entity_type, code, name_zh=row.get("name"), dry_run=dry_run
        )
        if created:
            created_entities.add(code)

        values: dict[str, str] = {}
        bad = False
        for field_name in fields:
            try:
                v = _parse_value(field_name, row.get(field_name))
            except SeedRowError as exc:
                report.rejected.append({"row": idx, "reason": str(exc), "raw": dict(row)})
                bad = True
                break
            if v is not None:
                values[field_name] = v
        if bad:
            continue
        if not values:
            report.rejected.append(
                {"row": idx, "reason": "no usable OHLCV field in row", "raw": dict(row)}
            )
            continue
        for field_name, value in values.items():
            concept_code = EQUITY_CONCEPT_MAP[field_name][0]
            new_obs.append(
                SemanticObservation(
                    concept_id=fields[field_name],
                    entity_type=entity_type,
                    entity_id=eid,
                    date=date,
                    granularity="day",
                    value=value,
                    unit=unit_of.get(concept_code, "CNY"),
                    source_used=source_id,
                    obs_month=obs_month_of(date),
                )
            )

    report.entities_created = tuple(sorted(created_entities))
    if dry_run:
        report.observations_written = len(new_obs)
        return report

    if new_obs:
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        dialect = s.bind.dialect.name if s.bind is not None else "sqlite"
        keys = ["concept_id", "entity_type", "entity_id", "date", "granularity", "source_used"]
        payload = [
            {
                "concept_id": o.concept_id,
                "entity_type": o.entity_type,
                "entity_id": o.entity_id,
                "date": o.date,
                "granularity": o.granularity,
                "value": o.value,
                "unit": o.unit,
                "source_used": o.source_used,
                "obs_month": o.obs_month,
                "fetched_at": dt.datetime.now(dt.timezone.utc).replace(tzinfo=None),
            }
            for o in new_obs
        ]
        insert = pg_insert if dialect.startswith("postgres") else sqlite_insert
        stmt = insert(SemanticObservation).values(payload)
        stmt = stmt.on_conflict_do_nothing(index_elements=keys).returning(SemanticObservation.id)
        written = len(s.execute(stmt).all())
        s.commit()
        report.observations_written = written
        report.observations_existing = len(payload) - written
    return report


def ingest_sina_equity(
    s: Session,
    entity_type: str,
    codes: Sequence[str] | None = None,
    *,
    datalen: int = 1023,
    timeout: float = 15.0,
    dry_run: bool = False,
    source_id: str | None = None,
    http_get: HttpGet | None = None,
    today: dt.date | None = None,
) -> dict:
    """抓 ``codes`` 的日线并落库；返回 {state, source_id, fetches, import, watermark}。

    ``state``：ok / partial（部分抓取失败）/ fetch_failed（全失败，不写）。
    """
    from fd_open_data_mcp.price_sources.watermark import derive_watermark

    entity_type = str(entity_type)
    sid = source_id or default_source_id(entity_type)
    bare_codes = tuple(dict.fromkeys(normalize_equity_symbol(c) for c in (codes or default_codes(entity_type))))
    if not bare_codes:
        raise ValueError("codes must be non-empty")

    fetches: list[dict[str, Any]] = []
    all_rows: list[dict[str, str]] = []
    failed = 0
    for code in bare_codes:
        try:
            res = fetch_sina_equity_daily(
                code, entity_type=entity_type, datalen=datalen, timeout=timeout, http_get=http_get
            )
        except SinaEquityError as exc:
            failed += 1
            fetches.append({"code": code, "ok": False, "error": str(exc)})
            continue
        item = res.to_dict()
        item["ok"] = True
        fetches.append(item)
        all_rows.extend(res.rows)

    if failed and not all_rows:
        return {
            "state": "fetch_failed", "source_id": sid, "dry_run": dry_run,
            "fetches": fetches, "import": None, "watermark": None,
        }

    report = import_equity_daily(
        s, all_rows, entity_type=entity_type, source_id=sid, dry_run=dry_run
    )
    mark: dict | None = None
    if not dry_run:
        mark = derive_watermark(
            s,
            source_id=sid,
            entity_type=entity_type,
            concept_codes=("price.close",),
            reference_basket=bare_codes,
            today=today,
        ).to_dict()
    return {
        "state": "ok" if failed == 0 else "partial",
        "source_id": sid,
        "dry_run": dry_run,
        "fetches": fetches,
        "import": report.to_dict(),
        "watermark": mark,
    }


__all__ = [
    "DEFAULT_FUND_CODES",
    "DEFAULT_STOCK_CODES",
    "EQUITY_CONCEPT_MAP",
    "FUND_SOURCE_ID",
    "STOCK_SOURCE_ID",
    "SinaEquityError",
    "SinaEquityFetch",
    "ensure_equity_concepts",
    "ensure_equity_entity",
    "fetch_sina_equity_daily",
    "import_equity_daily",
    "ingest_sina_equity",
    "normalize_equity_symbol",
    "sina_equity_symbol",
]