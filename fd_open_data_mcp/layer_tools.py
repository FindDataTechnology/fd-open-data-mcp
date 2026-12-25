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
from fd_open_data_mcp.bench.verdict import VerdictLedger, verdict_summary
from fd_open_data_mcp.layers.health import HEALTH_SCHEMA, dataset_ids, health_one
from fd_open_data_mcp.layers.query import query_concept
from fd_open_data_mcp.layers.stores import BindingStore, DatasetStore, RawStore

#: 兼容旧名（模块内/旧脚本可能引用过）。
_dataset_ids = dataset_ids
_health_one = health_one


def _with_verdict(row: dict, ledger: VerdictLedger) -> dict:
    """健康行 + bench 判定摘要（W2）：没有判定 → verdict=None，不假装可信。"""
    row["verdict"] = verdict_summary(row.get("dataset_id", ""), row.get("version"), ledger)
    return row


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
            as_of, watermark, freshness{state,lag_days,slack_days},
            trust{verdict,evaluated_version,ruler_key,ruler_digest,gate,as_of,
            criteria}, rows[]}``
            where each row is ``{period, value, <grain fields>, unit}`` and
            ``trust.verdict`` ∈ pass|fail|inconclusive|stale|unverified.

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
            versions_total, lineage_captures, parser,
            verdict{outcome,matches_current_version,evaluated_version,ruler_key,
            ruler_digest,gate,as_of,criteria}|null}]}``
            where ``verdict`` is the latest bench ruler verdict (null when the
            dataset has never been judged — never a fake "pass").
        """
        dataset_store = DatasetStore()
        raw_store = RawStore()
        ledger = VerdictLedger(root=dataset_store.root)
        today = date.today()
        if dataset_id is not None and dataset_id.strip():
            target = dataset_id.strip()
            if dataset_store.load_spec(target) is None and dataset_store.get_latest(target) is None:
                raise ValueError(f"dataset 不存在：{target}")
            ids = [target]
        else:
            ids = dataset_ids(dataset_store)
        return {
            "schema": HEALTH_SCHEMA,
            "today": today.isoformat(),
            "layers_root": str(dataset_store.root),
            "datasets": [
                _with_verdict(health_one(dataset_store, raw_store, did, today), ledger)
                for did in ids
            ],
        }