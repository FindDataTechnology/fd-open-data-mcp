"""Data-layers read tools (data-layers-contract v0): L2/L3 的只读查询面。

两个工具，都只读本地 layers store（默认 ``~/.finddata/layers``，`FD_LAYERS_ROOT` 覆盖）：

* ``dataset_query(concept)``  — 一行概念 → ``QueryEnvelope``：
  ``dataset_version / as_of / watermark / freshness / rows``（口径见
  ``docs/data-layers-contract.md`` §3）。没有已 review 的 ConceptBinding 或没有
  通过质量门的版本时**显式报错**，不返回空序列。
* ``dataset_health(dataset_id?)`` — 数据集健康：最新通过版本 / 质量门 / 水位 /
  新鲜度 / 版本数 / lineage capture 数。不传 dataset_id 时列全部 dataset。

不访问网络、不触发抓取、不写任何东西。
"""
from __future__ import annotations

from datetime import date

from fastmcp import FastMCP

from fd_open_data_mcp.annotations import annotations_for
from fd_open_data_mcp.layers.query import _as_of, _freshness, query_concept
from fd_open_data_mcp.layers.stores import BindingStore, DatasetStore, RawStore

HEALTH_SCHEMA = "data-layers-health/v0"


def _dataset_ids(dataset_store: DatasetStore) -> list[str]:
    base = dataset_store.root / "datasets"
    if not base.exists():
        return []
    return sorted(p.name for p in base.iterdir() if p.is_dir())


def _health_one(dataset_store: DatasetStore, raw_store: RawStore, dataset_id: str, today: date) -> dict:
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


def register_layer_tools(mcp: FastMCP) -> None:
    """Attach the two data-layers read tools to the given FastMCP instance."""

    @mcp.tool(annotations=annotations_for("dataset_query"))
    def dataset_query(concept: str) -> dict:
        """Query one concept through the layered data contract (read-only).

        Reads the local layered store only (no network, no crawl trigger):
        a reviewed ConceptBinding resolves ``concept`` → (dataset_id, column),
        then the latest quality-passing DatasetVersion is projected into a
        QueryEnvelope carrying provenance and freshness.

        Args:
            concept: Concept code bound in L2, e.g. ``price.avg``.

        Returns:
            ``{concept, dataset_id, column, unit, source_id, dataset_version,
            as_of, watermark, freshness{state,lag_days,slack_days}, rows[]}``
            where each row is ``{period, value, <grain fields>, unit}``.

            Raises an explicit error when the concept has no reviewed binding
            or the dataset has no quality-passing version — never an empty
            series pretending to be a data gap.
        """
        name = (concept or "").strip()
        if not name:
            raise ValueError("concept 不能为空")
        try:
            return query_concept(
                name,
                dataset_store=DatasetStore(),
                binding_store=BindingStore(),
                raw_store=RawStore(),
            )
        except KeyError as exc:
            raise ValueError(str(exc.args[0]) if exc.args else str(exc)) from exc

    @mcp.tool(annotations=annotations_for("dataset_health"))
    def dataset_health(dataset_id: str | None = None) -> dict:
        """Dataset health for the layered store (read-only).

        Args:
            dataset_id: Optional dataset id (e.g. ``dounan-flower-price.quotes``).
                Omitted → every dataset in the store.

        Returns:
            ``{schema, today, layers_root, datasets: [{dataset_id, state,
            version, rows_count, watermark, coverage, quality{ok,failed},
            freshness{state,lag_days,slack_days}, as_of, built_at,
            versions_total, lineage_captures, parser}]}``.
        """
        dataset_store = DatasetStore()
        raw_store = RawStore()
        today = date.today()
        if dataset_id is not None and dataset_id.strip():
            target = dataset_id.strip()
            if dataset_store.load_spec(target) is None and dataset_store.get_latest(target) is None:
                raise ValueError(f"dataset 不存在：{target}")
            ids = [target]
        else:
            ids = _dataset_ids(dataset_store)
        return {
            "schema": HEALTH_SCHEMA,
            "today": today.isoformat(),
            "layers_root": str(dataset_store.root),
            "datasets": [_health_one(dataset_store, raw_store, did, today) for did in ids],
        }