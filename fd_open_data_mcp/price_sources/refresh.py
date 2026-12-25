"""五条价格族的**定时刷新**入口（按首选源逐族补数，然后重算新鲜度矩阵）。

为什么在 fd-open-data-mcp 里而不是在某个产品脚本里：五族的首选源、抓取实现、
落库口径都登记在 ``price_sources``（声明 + 各源的 ingest 函数），刷新只是"按声明
找到唯一的首选源，调用它对应的增量 ingest"。消费方（launchd / CronJob / 手工）只
跑一条命令：

    FD_OPEN_DATA_MCP_DATABASE_URL=... python -m fd_open_data_mcp.price_sources.refresh

环境变量：
* ``FD_YF_PROXY``  —— 美股（us_equity_yfinance_daily）与 crypto（crypto_yfinance_daily）
  的 yfinance 出口；直连 Yahoo 403，必须给。
* ``FD_REFRESH_ONLY`` —— 逗号分隔的族名（调试/单族重试），缺省五族全跑。

退出码：0 = 五族全部 state=ok 且矩阵 families_stale == 0；1 = 有族失败或仍陈旧。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
from typing import Any, Callable, Sequence

from sqlalchemy.orm import Session

#: 五条价格族（与 declarations.yaml 的 price_families 同序）
PRICE_FAMILIES = (
    "price.stock.daily",
    "price.fund.daily",
    "price.index.daily",
    "price.us_equity.daily",
    "price.crypto.daily",
)

CRYPTO_CONCEPT_CODES = ("CRYPTO_OPEN", "CRYPTO_HIGH", "CRYPTO_LOW", "CRYPTO_PRICE", "CRYPTO_VOLUME")


def _refresh_sina(s: Session, entity_type: str, today: dt.date) -> dict[str, Any]:
    if entity_type == "index":
        from fd_open_data_mcp.price_sources.index_sina import ingest_index_sina

        out = ingest_index_sina(s, today=today)
    else:
        from fd_open_data_mcp.price_sources.equity_sina import ingest_sina_equity

        out = ingest_sina_equity(s, entity_type, today=today)
    return {"outcome": out.get("state"), "source_id": out.get("source_id"),
            "import": out.get("import"), "watermark": out.get("watermark")}


def _refresh_yfinance_equity(s: Session, today: dt.date, days: int) -> dict[str, Any]:
    from fd_open_data_mcp.price_sources.us_equity_yf import ingest_us_equity

    out = ingest_us_equity(s, today=today, days=days)
    return {"outcome": out.get("state"), "source_id": out.get("source_id"),
            "import": out.get("import"), "watermark": out.get("watermark"),
            "fetches": out.get("fetches")}


def _refresh_crypto(s: Session, today: dt.date, lookback_days: int) -> dict[str, Any]:
    """按读面回源（ranked source = yfinance）刷最近 ``lookback_days`` 天。

    走 ``_read_range_one_ex`` 而不是另写一条 yfinance 直抓：这是 crypto 的
    既有补数通道（range 回源 → extract_series → 写 semantic_observations），
    刷新只是"定时触发同一个回源"。
    """
    from fd_open_data_mcp.fetch.dispatch import _read_range_one_ex
    from fd_open_data_mcp.models import Concept, Entity

    start = (today - dt.timedelta(days=lookback_days)).isoformat()
    # 昨天的 UTC 日线才算收完：Yahoo 的 "今天" 日线要么还没有、要么是未收盘的半根。
    # 若把 end 设成 today，_plan_range_read 会把今天当唯一未定型尾段去回源，而
    # yfinance 的 end 排他 + 当日 bar 未生成 → 空结果 → 被记成 cache_degraded 假失败。
    end = (today - dt.timedelta(days=1)).isoformat()
    entities = (
        s.query(Entity).filter(Entity.entity_type == "crypto").order_by(Entity.code).all()
    )
    concepts = (
        s.query(Concept)
        .filter(Concept.code.in_(list(CRYPTO_CONCEPT_CODES)), Concept.entity_type == "crypto")
        .order_by(Concept.code)
        .all()
    )
    if not entities or not concepts:
        return {"outcome": "no_data", "source_id": "crypto_yfinance_daily",
                "detail": "no crypto entities/concepts registered"}
    pairs: list[dict[str, Any]] = []
    degraded = 0
    for ent in entities:
        for conc in concepts:
            res = _read_range_one_ex(s, conc.id, "crypto", ent.id, start, end)
            served = res.get("served_from")
            if served == "cache_degraded":
                degraded += 1
            pairs.append({
                "entity": ent.code, "concept": conc.code, "served_from": served,
                "rows": len(res.get("values") or []),
                "sources_failed": res.get("sources_failed") or [],
            })
    ok = degraded == 0 and all(p["rows"] > 0 for p in pairs)
    return {"outcome": "ok" if ok else "partial", "source_id": "crypto_yfinance_daily",
            "pairs": pairs, "degraded": degraded}


def refresh_family(
    s: Session,
    family: str,
    registry,
    *,
    today: dt.date | None = None,
    us_days: int = 400,
    crypto_lookback_days: int = 14,
) -> dict[str, Any]:
    """按声明找到 ``family`` 的唯一首选源，调对应 ingest，返回结果摘要。"""
    day = today or dt.date.today()
    decl = registry.resolve_for_family(family)
    sid = decl.source_id
    etype = decl.watermark_probe.entity_type
    if sid == "us_equity_yfinance_daily":
        out = _refresh_yfinance_equity(s, day, us_days)
    elif sid == "crypto_yfinance_daily":
        out = _refresh_crypto(s, day, crypto_lookback_days)
    elif decl.access.kind == "sina_kline":
        out = _refresh_sina(s, etype, day)
    else:
        out = {"outcome": "unsupported", "source_id": sid,
               "detail": f"no refresh handler for access.kind={decl.access.kind!r}"}
    out["family"] = family
    out["outcome"] = out.pop("outcome", out.get("state", "unknown"))
    return out


def refresh_all(
    s: Session,
    *,
    families: Sequence[str] | None = None,
    today: dt.date | None = None,
    registry=None,
    us_days: int = 400,
    crypto_lookback_days: int = 14,
) -> dict[str, Any]:
    """刷新 ``families``（缺省五族）并返回 ``{families, summary, matrix}``。"""
    from fd_open_data_mcp.price_sources.declarations import load_registry
    from fd_open_data_mcp.price_sources.supply_matrix import build_supply_matrix

    day = today or dt.date.today()
    reg = registry or load_registry()
    wanted = tuple(families or PRICE_FAMILIES)
    out: dict[str, Any] = {}
    for fam in wanted:
        try:
            out[fam] = refresh_family(
                s, fam, reg, today=day, us_days=us_days, crypto_lookback_days=crypto_lookback_days
            )
        except Exception as exc:  # noqa: BLE001 - 单族失败不拖垮整轮
            out[fam] = {"family": fam, "outcome": "error", "detail": f"{type(exc).__name__}: {exc}"}
    matrix = build_supply_matrix(s, registry=reg, today=day)
    by_family = {f.get("price_family") or f.get("family"): f for f in matrix.get("families", [])}
    # 真相以刷新后的供给矩阵为准：单次回源"失败"可能是当日 bar 还没出（正常），
    # 所以 outcome 由矩阵的 is_stale 定，不拿回源瞬间的状态冒充结论。
    for fam, rec in out.items():
        mf = by_family.get(fam) or {}
        rec["as_of"] = mf.get("as_of")
        rec["is_stale"] = mf.get("is_stale")
        rec["stale_reason"] = mf.get("stale_reason")
        rec["handler_outcome"] = rec.get("outcome")
        if rec.get("outcome") == "error":
            pass  # 处理函数抛异常：保留 error，不被矩阵结论覆盖
        else:
            rec["outcome"] = "ok" if mf.get("is_stale") is False else "stale"
    return {"today": day.isoformat(), "families": out, "summary": matrix.get("summary"),
            "matrix_families": matrix.get("families")}


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Refresh all price families from their preferred sources.")
    ap.add_argument("--today", help="YYYY-MM-DD override (default: today)")
    ap.add_argument("--only", default=os.environ.get("FD_REFRESH_ONLY", ""),
                    help="comma-separated price families (default: all five)")
    ap.add_argument("--us-days", type=int, default=400)
    ap.add_argument("--crypto-lookback-days", type=int, default=14)
    args = ap.parse_args(argv)

    day = dt.date.fromisoformat(args.today) if args.today else dt.date.today()
    families = tuple(f.strip() for f in args.only.split(",") if f.strip()) or None

    from fd_open_data_mcp.db import get_database

    db = get_database()
    s = db.get_session()
    try:
        report = refresh_all(
            s, families=families, today=day,
            us_days=args.us_days, crypto_lookback_days=args.crypto_lookback_days,
        )
    finally:
        s.close()
    print(json.dumps(report, ensure_ascii=False, default=str))
    bad = [f for f, r in report["families"].items() if r.get("outcome") != "ok"]
    stale = (report.get("summary") or {}).get("families_stale", 0) or 0
    return 1 if (bad or stale) else 0


if __name__ == "__main__":
    raise SystemExit(main())