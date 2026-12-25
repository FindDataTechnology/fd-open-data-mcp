"""L3 查询面：只读 L2 的 DatasetVersion 与 ConceptBinding，组装 QueryEnvelope。

读取方（MCP 工具 / 看板 / 报告）只认这一份信封：
  concept / dataset_version / as_of / watermark / freshness / trust / rows
不读 raw、不碰 URL、不知道抓取与解析。

``trust``（ai-native-substrate W2）：该 dataset 最近一次 bench 判定的摘要——取数的人
（或 agent）不用另调工具就能判「这份数据可不可信」：verdict ∈ pass|fail|inconclusive|
stale|unverified（stale=判定针对的是旧版本；unverified=还没有判定，不假装可信）。
"""
from __future__ import annotations

from datetime import date

from .stores import BindingStore, DatasetStore, RawStore


def _as_of(version, raw_store: RawStore | None, source_id: str) -> str:
    """as_of = lineage captures 的最大 fetched_at；没有 capture 记录时退回 built_at。"""
    if raw_store is not None:
        fetched: list[str] = []
        for cid in version.lineage.get("capture_ids", []) or []:
            cap = raw_store.get_capture(source_id, cid)
            if cap is not None and cap.fetched_at:
                fetched.append(cap.fetched_at)
        if fetched:
            return max(fetched)
    return version.built_at


def _freshness(version, slack_days: int, today: date) -> dict:
    if not version.watermark:
        return {"state": "unknown", "lag_days": None, "slack_days": slack_days}
    try:
        wm = date.fromisoformat(str(version.watermark)[:10])
    except ValueError:
        return {"state": "unknown", "lag_days": None, "slack_days": slack_days}
    lag = (today - wm).days
    return {
        "state": "fresh" if lag <= slack_days else "stale",
        "lag_days": lag,
        "slack_days": slack_days,
    }


def query_concept(
    concept: str,
    *,
    dataset_store: DatasetStore,
    binding_store: BindingStore,
    raw_store: RawStore | None = None,
    today: date | None = None,
    conventions=None,
) -> dict:
    """一行概念 → QueryEnvelope。没有已 review 的绑定 / 没有通过的版本 → KeyError。

    ``conventions``（W4）：给一个 ``ConventionStore`` 时，把该 concept 的口径约定
    套进信封——``prefer_dataset`` 选绑定、``round`` 把 value 四舍五入、``note``
    只回显；信封 ``conventions`` 列出套用结果（applied / reason）。没传就不套。
    """
    bindings = binding_store.list(concept, reviewed_only=True)
    if not bindings:
        raise KeyError(f"没有已 review 的 ConceptBinding: {concept}")
    convention = None
    if conventions is not None:
        try:
            convention = conventions.get(concept)
        except Exception:  # noqa: BLE001 — 约定读不到不拦取数
            convention = None
    from fd_open_data_mcp.conventions import (
        apply_rows,
        convention_summary,
        select_binding,
    )

    bidx, applied_binding, reason_binding = select_binding(convention, bindings)
    b = bindings[bidx]
    spec = dataset_store.load_spec(b.dataset_id)
    if spec is None:
        raise KeyError(f"dataset spec 不存在: {b.dataset_id}")
    version = dataset_store.get_latest(b.dataset_id)
    if version is None:
        raise KeyError(f"dataset 没有通过质量门的版本: {b.dataset_id}")
    if b.column not in spec.column_names():
        raise ValueError(f"binding 列 {b.column!r} 不在 dataset {b.dataset_id} 的 spec 中")

    extra_grain = [c for c in spec.grain if c != spec.period_field]
    has_unit_col = "unit" in spec.column_names()
    rows: list[dict] = []
    for r in version.rows:
        row = {"period": r.get(spec.period_field), "value": r.get(b.column)}
        for c in extra_grain:
            row[c] = r.get(c)
        row["unit"] = (r.get("unit") if has_unit_col else None) or b.unit or (spec.column(b.column) or {}).get("unit")
        rows.append(row)

    rows, applied_rows, reason_rows = apply_rows(convention, rows)
    conventions_out: list[dict] = []
    if convention:
        kind = convention.get("kind")
        if kind == "prefer_dataset":
            applied, reason = applied_binding, reason_binding
        elif kind == "round":
            applied, reason = applied_rows, reason_rows
        else:  # note / 未知 kind：advisory
            applied, reason = False, "advisory"
        conventions_out.append(convention_summary(convention, applied=applied, reason=reason))

    return {
        "concept": concept,
        "dataset_id": b.dataset_id,
        "column": b.column,
        "unit": b.unit or (spec.column(b.column) or {}).get("unit"),
        "source_id": spec.source_id,
        "dataset_version": version.version,
        "as_of": _as_of(version, raw_store, spec.source_id),
        "watermark": version.watermark,
        "freshness": _freshness(version, spec.freshness_slack_days, today or date.today()),
        "trust": _trust(b.dataset_id, version.version, dataset_store.root),
        "conventions": conventions_out,
        "rows": rows,
    }


def _trust(dataset_id: str, version: str, root) -> dict:
    """bench 判定摘要进信封；账本读不到（缺文件/坏行）也不拖垮查询 → unverified。"""
    from fd_open_data_mcp.bench.verdict import VerdictLedger, trust_block

    try:
        return trust_block(dataset_id, version, VerdictLedger(root=root))
    except Exception:  # noqa: BLE001 - trust is advisory; the data must still be served
        return {"verdict": "unverified", "evaluated_version": None, "ruler_key": None,
                "ruler_digest": None, "gate": None, "as_of": None, "criteria": None,
                "note": "verdict 账本不可读"}