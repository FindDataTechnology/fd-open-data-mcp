"""L2 数据集健康快照：`dataset_health` 工具与 bench 判定共用的**唯一**计算入口。

放在 layers 里（而不是 layer_tools）是为了让判尺（`bench/verdict.py`）与 MCP 工具
读同一份事实，同时不把 fastmcp 拖进离线 tick / CLI 路径。纯只读：不写盘、不联网。
"""
from __future__ import annotations

from datetime import date

from .query import _as_of, _freshness
from .stores import DatasetStore, RawStore

HEALTH_SCHEMA = "data-layers-health/v0"


def dataset_ids(dataset_store: DatasetStore) -> list[str]:
    base = dataset_store.root / "datasets"
    if not base.exists():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir())


def health_one(dataset_store: DatasetStore, raw_store: RawStore, dataset_id: str, today: date) -> dict:
    """One dataset's health row. 没有通过质量门的版本 → state=no_passing_version。"""
    spec = dataset_store.load_spec(dataset_id)
    latest = dataset_store.get_latest(dataset_id)
    versions = dataset_store.list_versions(dataset_id)
    if latest is None:
        return {
            "dataset_id": dataset_id,
            "state": "no_passing_version",
            "has_spec": spec is not None,
            "versions_total": len(versions),
        }
    slack = spec.freshness_slack_days if spec is not None else 3
    failed = [c["id"] for c in latest.quality.get("checks", []) if not c.get("ok")]
    return {
        "dataset_id": dataset_id,
        "state": "ok",
        "parser": spec.parser if spec is not None else None,
        "version": latest.version,
        "rows_count": latest.rows_count,
        "watermark": latest.watermark,
        "coverage": latest.coverage,
        "quality": {"ok": bool(latest.quality.get("ok")), "failed": failed},
        "freshness": _freshness(latest, slack, today),
        "as_of": _as_of(latest, raw_store, spec.source_id if spec is not None else ""),
        "built_at": latest.built_at,
        "versions_total": len(versions),
        "lineage_captures": len(latest.lineage.get("capture_ids", []) or []),
    }