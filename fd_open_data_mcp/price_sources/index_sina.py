"""新浪指数日线通道（price-supply-recovery）。

## 为什么需要它

``price.index.daily`` 的首选源此前是 ``index-seed``（一次性 CSV 种子导入）：实测
全库零观测，而东财 ``push2his`` 从笔记本与集群均不可达。基准相对指标（超额 /
跟踪收益 / IR）全部依赖指数日线，所以必须换一条**现在就能出数**的上游。

``declarations.yaml`` 自己的备注指明了方向：``sina stock_zh_index_daily``。
本模块就是这条通道：只读公网行情（免 key），拉 4 条基准（沪深300 / 中证500 /
上证综指 / 深证成指），把行**原样**交给 :func:`import_index_seed` 落库，而
``source_used`` 写新 id ``index_sina_daily``——换上游＝换 source_id，不改旧口径
（``index-seed`` 的历史行与声明原样保留，只是不再首选）。

## 三条纪律（与 index_seed 同款）

1. **身份按实体类型分开**：``000300`` 既是指数又是股票代码（厦门港务）；落库与
   水位都按 ``(entity_type='index', code)``。
2. **不编数**：接口给什么写什么；缺字段的格子不落行（不插值、不前值填充），
   单行坏掉进 ``rejected`` 并带原因。
3. **不静默截断**：某个指数抓取失败进 ``fetches[].error``，其余指数照常导入；
   全部失败时 ``state='fetch_failed'`` 而不是抛一个半截报告。

复权：指数不做复权，声明层登记 ``adjustment=not_applicable``（空值 ≠ 不适用）。
"""
from __future__ import annotations

import datetime as dt
import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from sqlalchemy.orm import Session

from fd_open_data_mcp.price_sources.declarations import SourceDeclaration
from fd_open_data_mcp.price_sources.index_seed import (
    import_index_seed,
    normalize_index_symbol,
)
from fd_open_data_mcp.price_sources.watermark import derive_watermark

logger = logging.getLogger(__name__)

#: 与 akshare ``stock_zh_index_daily`` 同一上游（新浪 K 线 JSON，免 key）。
SINA_KLINE_URL = (
    "https://quotes.sina.cn/cn/api/json_v2.php/"
    "CN_MarketDataService.getKLineData"
)

#: 注册表里的 source_id（= 落库 source_used；不设 db_source，直查同名源）。
DEFAULT_SOURCE_ID = "index_sina_daily"

#: 基准候选：沪深300 / 中证500 / 上证综指 / 深证成指（与 index-seed 篮一致）。
DEFAULT_BENCHMARK_CODES = ("000300", "000905", "000001", "399001")

BENCHMARK_NAMES: dict[str, str] = {
    "000300": "沪深300",
    "000905": "中证500",
    "000001": "上证综指",
    "399001": "深证成指",
}

#: 新浪 kline 返回的字段 → index_seed 行字段（都已同名；显式列出是为了可读）。
_KLINE_FIELDS = ("open", "high", "low", "close", "volume")

_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) fd-open-data-mcp/index-sina"

#: ``(url, timeout) -> text``。测试注入假响应；生产用 requests。
HttpGet = Callable[[str, float], str]


class SinaIndexError(RuntimeError):
    """新浪指数通道失败（网络、非 200、非 JSON、形状不对）。"""


@dataclass(frozen=True)
class SinaIndexFetch:
    """一个指数的抓取结果。``rows`` 可直接喂 :func:`import_index_seed`。"""

    code: str
    sina_symbol: str
    url: str
    rows: tuple[dict[str, str], ...] = ()
    rejected: tuple[dict[str, Any], ...] = ()

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "sina_symbol": self.sina_symbol,
            "url": self.url,
            "rows": len(self.rows),
            "rejected": len(self.rejected),
            "first_date": self.rows[0]["date"] if self.rows else None,
            "last_date": self.rows[-1]["date"] if self.rows else None,
        }


def sina_symbol(code: str) -> str:
    """``000300`` -> ``sh000300``；``399001`` -> ``sz399001``。

    指数代码的交易所归属：399 开头（深证系列）在深交所；其余 6 位指数代码在
    上交所（000/950 等）。带后缀的输入先按 :func:`normalize_index_symbol` 剥成裸码。
    """
    bare = normalize_index_symbol(code)
    if bare.startswith("399"):
        return "sz" + bare
    return "sh" + bare


def kline_url(symbol: str, *, datalen: int = 1023) -> str:
    """拼 URL。``datalen`` 是新浪接口的"最近 N 根"参数（上限约 1023）。"""
    return f"{SINA_KLINE_URL}?symbol={symbol}&scale=240&ma=no&datalen={int(datalen)}"


def _default_http_get(url: str, timeout: float) -> str:
    import requests

    try:
        resp = requests.get(url, timeout=timeout, headers={"User-Agent": _UA})
    except Exception as exc:  # 网络层失败统一归口，调用方只看 SinaIndexError
        raise SinaIndexError(f"GET {url} failed: {type(exc).__name__}: {exc}") from exc
    if resp.status_code != 200:
        raise SinaIndexError(f"GET {url} returned HTTP {resp.status_code}")
    return resp.text


def _clean(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if text == "" or text.lower() in ("na", "nan", "null", "-", "none"):
        return None
    return text


def _valid_date(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text[:10]).isoformat()
    except ValueError:
        return None


def parse_sina_kline(
    payload: Any, *, code: str
) -> tuple[tuple[dict[str, str], ...], tuple[dict[str, Any], ...]]:
    """把新浪 kline JSON 解析成 index_seed 行。

    返回 ``(rows, rejected)``：``rows`` 按日期升序，字段为
    ``symbol/date/open/high/low/close/volume``（空字段不出现）；``rejected`` 记录
    被丢弃的行与原因（日期不合法、缺 close、整行无可用字段）。

    只接受"是 list"的形状：把错误页面/对象当空序列会变成"这个指数没数据"的假
    结论——这是本仓最贵的一类 bug，故非 list 一律抛 :class:`SinaIndexError`。
    """
    if not isinstance(payload, list):
        raise SinaIndexError(
            f"sina kline payload for {code!r} is not a JSON array "
            f"(got {type(payload).__name__})"
        )

    bare = normalize_index_symbol(code)
    rows: list[dict[str, str]] = []
    rejected: list[dict[str, Any]] = []

    for idx, item in enumerate(payload):
        if not isinstance(item, Mapping):
            rejected.append({"index": idx, "reason": "row is not an object", "raw": item})
            continue
        date = _valid_date(item.get("day", item.get("date")))
        if date is None:
            rejected.append({"index": idx, "reason": "invalid or missing day", "raw": dict(item)})
            continue
        row: dict[str, str] = {"symbol": bare, "date": date}
        for field_name in _KLINE_FIELDS:
            v = _clean(item.get(field_name))
            if v is not None:
                row[field_name] = v
        if "close" not in row:
            rejected.append(
                {"index": idx, "reason": "missing close (a point needs a price)", "raw": dict(item)}
            )
            continue
        rows.append(row)

    rows.sort(key=lambda r: r["date"])
    return tuple(rows), tuple(rejected)


def fetch_sina_index_daily(
    code: str,
    *,
    datalen: int = 1023,
    timeout: float = 15.0,
    http_get: HttpGet | None = None,
) -> SinaIndexFetch:
    """抓一个指数的日线并解析。任何失败都抛 :class:`SinaIndexError`。"""
    bare = normalize_index_symbol(code)
    sym = sina_symbol(bare)
    url = kline_url(sym, datalen=datalen)
    getter = http_get or _default_http_get
    text = getter(url, timeout)
    try:
        payload = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise SinaIndexError(
            f"sina kline response for {bare!r} is not JSON: {str(text)[:80]!r}"
        ) from exc
    rows, rejected = parse_sina_kline(payload, code=bare)
    return SinaIndexFetch(
        code=bare, sina_symbol=sym, url=url, rows=rows, rejected=rejected
    )


def ingest_index_sina(
    s: Session,
    codes: Sequence[str] = DEFAULT_BENCHMARK_CODES,
    *,
    datalen: int = 1023,
    timeout: float = 15.0,
    dry_run: bool = False,
    source_id: str = DEFAULT_SOURCE_ID,
    http_get: HttpGet | None = None,
    today: dt.date | None = None,
) -> dict:
    """拉取基准指数日线并经 :func:`import_index_seed` 落库（幂等）。

    返回 ``{state, source_id, dry_run, fetches, import, watermark}``：

    * ``state``：``ok`` / ``partial``（部分指数抓取失败）/ ``fetch_failed``（全部失败）；
    * ``fetches``：逐指数结果（成功带 rows/rejected，失败带 ``error``）——不静默截断；
    * ``import``：:class:`SeedReport` 的 dict（``fetch_failed`` 时为 ``None``）；
    * ``watermark``：导入后当场派生的水位（``dry_run`` 时为 ``None``）。
    """
    bare_codes = tuple(dict.fromkeys(normalize_index_symbol(c) for c in codes))
    if not bare_codes:
        raise ValueError("codes must be non-empty")

    fetches: list[dict[str, Any]] = []
    all_rows: list[dict[str, str]] = []
    failed = 0
    for code in bare_codes:
        try:
            res = fetch_sina_index_daily(
                code, datalen=datalen, timeout=timeout, http_get=http_get
            )
        except SinaIndexError as exc:
            failed += 1
            fetches.append({"code": code, "ok": False, "error": str(exc)})
            continue
        item = res.to_dict()
        item["ok"] = True
        fetches.append(item)
        all_rows.extend(res.rows)

    if failed and not all_rows:
        return {
            "state": "fetch_failed",
            "source_id": source_id,
            "dry_run": dry_run,
            "fetches": fetches,
            "import": None,
            "watermark": None,
        }

    report = import_index_seed(s, all_rows, source_id=source_id, dry_run=dry_run)
    mark: dict | None = None
    if not dry_run:
        mark = derive_watermark(
            s,
            source_id=source_id,
            entity_type="index",
            concept_codes=("price.close",),
            reference_basket=bare_codes,
            today=today,
        ).to_dict()
    state = "ok" if failed == 0 else "partial"
    return {
        "state": state,
        "source_id": source_id,
        "dry_run": dry_run,
        "fetches": fetches,
        "import": report.to_dict(),
        "watermark": mark,
    }


def source_declaration() -> SourceDeclaration:
    """当前注册表里的 ``index_sina_daily`` 声明（消费方按 registry 取，不各自写字面量）。"""
    from fd_open_data_mcp.price_sources.registry import resolve_source

    return resolve_source(DEFAULT_SOURCE_ID)


__all__ = [
    "BENCHMARK_NAMES",
    "DEFAULT_BENCHMARK_CODES",
    "DEFAULT_SOURCE_ID",
    "SINA_KLINE_URL",
    "SinaIndexError",
    "SinaIndexFetch",
    "fetch_sina_index_daily",
    "ingest_index_sina",
    "kline_url",
    "parse_sina_kline",
    "sina_symbol",
    "source_declaration",
]