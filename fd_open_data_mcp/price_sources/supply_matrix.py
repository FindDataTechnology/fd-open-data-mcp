"""行情源供给矩阵（price-supply-recovery）：一张给人和 agent 都能看的总表。

回答的问题只有一个：**此刻每个已登记的行情源，水位到哪天、算不算陈旧、能不能对客。**
列 = 市场 × 资产 × 频率 × source_id × watermark × license_state × is_stale。

## 口径（三条，都写在返回里，不靠读代码猜）

1. **水位不在这里算**：复用 :func:`derive_watermarks`（参照篮、只读、不缓存）。
   本模块只做「水位 → 是否陈旧」的判定与整形。
2. **滞后按工作日近似**：库里还没有交易所日历（报告 P1-6 第 4 条是独立事项），
   在日历落库前用「周一至周五」近似交易日。近似方向是**高估滞后**（节假日也被
   算作交易日）→ 更早报 ``is_stale``，与水位取参照篮下界同一安全方向。
3. **读不到 ≠ 没有**：源查询失败 → ``watermark.status='unreachable'`` 且
   ``is_stale=None``（判不出，绝不写成 True/False）；篮内零行 → ``no_data`` 且
   ``is_stale=True``（零观测本来就是陈旧）。
"""
from __future__ import annotations

import datetime as dt
from typing import Any, Mapping, Sequence

from sqlalchemy.orm import Session

from fd_open_data_mcp.price_sources.declarations import (
    FamilyNotClaimed,
    SourceDeclaration,
    SourceRegistry,
    load_registry,
)
from fd_open_data_mcp.price_sources.watermark import (
    METHOD_BASKET,
    NO_DATA,
    UNREACHABLE,
    Watermark,
    derive_watermarks,
)

SCHEMA = "fd-open-data-mcp.price-supply-matrix.v1"

#: 超阈值（交易日）：报告口径「如交易日 2 天」。
DEFAULT_STALE_AFTER_TRADING_DAYS = 2

#: 日历口径标识：工作日近似，非交易所日历。
CALENDAR_WEEKDAY_APPROX = "weekday_approximation"


def _as_date(value: str | dt.date | None) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = str(value).strip()[:10]
    if not text:
        return None
    try:
        return dt.date.fromisoformat(text)
    except ValueError:
        return None


def business_days_between(as_of: str | dt.date, today: str | dt.date) -> int:
    """``(as_of, today]`` 之间的工作日数（不含 as_of、含 today）。

    ``as_of`` 就是最新观测日，所以「距最新数据的交易日数」正是这个开区间计数：
    as_of=周五、today=周一 → 1（只数周一）。today <= as_of → 0。
    """
    start = _as_date(as_of)
    end = _as_date(today)
    if start is None or end is None or end <= start:
        return 0
    days = (end - start).days
    full_weeks, rem = divmod(days, 7)
    count = full_weeks * 5
    wd = start.weekday()
    for i in range(1, rem + 1):
        if (wd + i) % 7 < 5:
            count += 1
    return count


def staleness(
    *,
    status: str,
    as_of: str | None,
    today: dt.date,
    max_lag_days: int = DEFAULT_STALE_AFTER_TRADING_DAYS,
) -> dict[str, Any]:
    """水位 → (lag_trading_days, is_stale, stale_reason)。语义见模块 docstring 第 3 条。"""
    if status == UNREACHABLE:
        return {
            "lag_trading_days": None,
            "is_stale": None,
            "stale_reason": "watermark_unreachable",
        }
    if status == NO_DATA or not as_of:
        return {
            "lag_trading_days": None,
            "is_stale": True,
            "stale_reason": "no_data",
        }
    lag = business_days_between(as_of, today)
    stale = lag > max_lag_days
    return {
        "lag_trading_days": lag,
        "is_stale": stale,
        "stale_reason": "lag_exceeds_threshold" if stale else None,
    }


def unreachable_watermarks(
    registry: SourceRegistry, reason: str
) -> dict[str, Watermark]:
    """库里一行都查不到时（DSN 连不上）的形状：每源 ``status='unreachable'``。

    不编造 ``no_data``：读不到与确实是空是两件事。``is_stale`` 会据此为 ``None``。
    """
    out: dict[str, Watermark] = {}
    for sid, decl in registry.sources.items():
        probe = decl.watermark_probe
        out[sid] = Watermark(
            source_id=sid,
            as_of=None,
            status=UNREACHABLE,
            method=METHOD_BASKET,
            basket=tuple(probe.reference_basket),
            lookback_days=probe.lookback_days,
            detail=reason,
        )
    return out


def _row_for(
    decl: SourceDeclaration,
    mark: Watermark,
    *,
    today: dt.date,
    max_lag_days: int,
) -> dict[str, Any]:
    st = staleness(
        status=mark.status,
        as_of=mark.as_of,
        today=today,
        max_lag_days=max_lag_days,
    )
    return {
        "source_id": decl.source_id,
        "price_families": list(decl.preferred_for),
        "is_preferred": bool(decl.preferred_for),
        "instrument_types": list(decl.instrument_types),
        "markets": list(decl.markets),
        "frequency": decl.frequency,
        "adjustment": decl.adjustment,
        "adjustment_anchor": decl.adjustment_anchor,
        "license_state": decl.license_state,
        "deliverable": decl.deliverable,
        "delivery": decl.delivery,
        "access_kind": decl.access.kind,
        "watermark": mark.to_dict(),
        **st,
    }


def build_supply_matrix(
    s: Session | None,
    *,
    registry: SourceRegistry | None = None,
    today: dt.date | None = None,
    stale_after_trading_days: int = DEFAULT_STALE_AFTER_TRADING_DAYS,
    full_scan: bool = False,
    marks: Mapping[str, Watermark] | None = None,
) -> dict[str, Any]:
    """单一只读的「数据覆盖与新鲜度矩阵」。

    ``marks`` 给定时不查库（用于 DSN 不可达时由 :func:`unreachable_watermarks`
    给出的全 ``unreachable`` 形状）；否则用 ``s`` 现算（不缓存）。
    """
    reg = registry or load_registry()
    day = today or dt.date.today()
    max_lag = max(0, int(stale_after_trading_days))

    if marks is None:
        if s is None:
            raise ValueError("build_supply_matrix needs a session or explicit marks")
        marks = derive_watermarks(s, reg.sources, full=full_scan, today=day)

    rows = [
        _row_for(decl, marks[sid], today=day, max_lag_days=max_lag)
        for sid, decl in reg.sources.items()
    ]

    families: list[dict[str, Any]] = []
    for fam in reg.price_families:
        try:
            owner = reg.resolve_for_family(fam).source_id
        except FamilyNotClaimed:
            owner = None
        row = next((r for r in rows if r["source_id"] == owner), None)
        families.append(
            {
                "family": fam,
                "preferred_source": owner,
                "as_of": row["watermark"]["as_of"] if row else None,
                "watermark_status": row["watermark"]["status"] if row else None,
                "is_stale": row["is_stale"] if row else None,
                "stale_reason": row["stale_reason"] if row else None,
                "deliverable": row["deliverable"] if row else None,
            }
        )

    summary = {
        "sources": len(rows),
        "preferred_sources": sum(1 for r in rows if r["is_preferred"]),
        "fresh": sum(1 for r in rows if r["is_stale"] is False),
        "stale": sum(1 for r in rows if r["is_stale"] is True),
        "unknown": sum(1 for r in rows if r["is_stale"] is None),
        "no_data": sum(1 for r in rows if r["watermark"]["status"] == NO_DATA),
        "unreachable": sum(1 for r in rows if r["watermark"]["status"] == UNREACHABLE),
        "deliverable": sum(1 for r in rows if r["deliverable"]),
        "families": len(families),
        "families_fresh": sum(1 for f in families if f["is_stale"] is False),
        "families_stale": sum(1 for f in families if f["is_stale"] is True),
        "families_unknown": sum(1 for f in families if f["is_stale"] is None),
    }

    out: dict[str, Any] = {
        "schema": SCHEMA,
        "state": "ok",
        "today": day.isoformat(),
        "stale_after_trading_days": max_lag,
        "calendar": CALENDAR_WEEKDAY_APPROX,
        "summary": summary,
        "families": families,
        "sources": rows,
    }
    if any(r["watermark"]["status"] == UNREACHABLE for r in rows):
        out["state"] = "partial"
    return out


__all__ = [
    "CALENDAR_WEEKDAY_APPROX",
    "DEFAULT_STALE_AFTER_TRADING_DAYS",
    "SCHEMA",
    "build_supply_matrix",
    "business_days_between",
    "staleness",
    "unreachable_watermarks",
]