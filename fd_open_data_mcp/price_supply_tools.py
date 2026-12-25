"""Price-supply freshness matrix MCP tool (price-supply-recovery).

``price_supply_matrix`` = 单一只读的「数据覆盖与新鲜度矩阵」：每个已登记的行情源
一行（市场 × 资产 × 频率 × source_id × watermark × license_state × is_stale），
外加每个价格族的首选源视图。口径与计算在
:mod:`fd_open_data_mcp.price_sources.supply_matrix`（MCP 工具与 CLI 共用同一函数）。
"""
from __future__ import annotations

import datetime as dt

from fastmcp import FastMCP

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.db import get_database
from fd_open_data_mcp.price_sources.declarations import load_registry
from fd_open_data_mcp.price_sources.supply_matrix import (
    DEFAULT_STALE_AFTER_TRADING_DAYS,
    build_supply_matrix,
    unreachable_watermarks,
)


def register_price_supply_tools(mcp: FastMCP) -> None:
    """Attach the price-supply matrix tool to the given FastMCP instance."""

    @mcp.tool(annotations=annotations_for("price_supply_matrix"))
    def price_supply_matrix(
        stale_after_trading_days: int = DEFAULT_STALE_AFTER_TRADING_DAYS,
        full_scan: bool = False,
    ) -> dict:
        """Price-supply coverage & freshness matrix (read-only).

        One row per declared price source: markets, instrument types, frequency,
        adjustment/caliber, license_state + deliverable, live watermark
        (``as_of`` / ``status`` / ``method``), and whether it is stale
        (``is_stale`` / ``lag_trading_days`` / ``stale_reason``). Also returns
        one entry per price family pointing at its preferred source.

        Staleness is measured in business days (weekday approximation — no
        exchange calendar yet, so holidays overstate lag: errs toward flagging
        stale). ``status='unreachable'`` → ``is_stale=None`` (cannot judge);
        ``status='no_data'`` → ``is_stale=True``.

        Args:
            stale_after_trading_days: lag above this many business days flags
                ``is_stale`` (default 2).
            full_scan: derive watermarks with a full scan instead of the
                reference basket (exact but slow).

        Returns:
            ``{schema, state, today, stale_after_trading_days, calendar,
            summary, families[], sources[]}``. A DB that cannot be reached is
            reported per source as ``watermark.status='unreachable'`` — never
            as zeros or fresh.
        """
        registry = load_registry()
        today = dt.date.today()
        threshold = max(0, int(stale_after_trading_days))
        try:
            session = get_database().get_session()
        except Exception as exc:  # noqa: BLE001 - 连不上库要照出矩阵，不能抛栈
            return build_supply_matrix(
                None,
                registry=registry,
                today=today,
                stale_after_trading_days=threshold,
                full_scan=full_scan,
                marks=unreachable_watermarks(
                    registry, f"session unavailable: {type(exc).__name__}: {exc}"
                ),
            )
        try:
            return build_supply_matrix(
                session,
                registry=registry,
                today=today,
                stale_after_trading_days=threshold,
                full_scan=full_scan,
            )
        finally:
            session.close()