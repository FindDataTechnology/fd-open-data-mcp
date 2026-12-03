"""修订行的保留期清理（唯一允许删除 ``observation_revisions`` 的路径）。

为什么必须显式配置
------------------
修订行是 as-of 回放的唯一依据。删掉它，那个时点就永远读不出来了。所以：

* **没有默认 TTL**。不传 `older_than_days` 就不删任何东西——"忘了配"不该等于"开始删历史"。
* **默认 `dry_run=True`**。要看清楚会删多少、会失去什么，再决定。
* **`batch` 行默认不删**。整段修订行是"这段历史不可逐点回放"的**唯一证据**；删掉它，
  那一段在查询里就会退化成"没有修订记录"，读者再也看不出它被批量重写过。要删必须
  显式 `include_batch=True`，且调用方应同时登记该区间的不可回放性。

删除不会制造"假的精确"
----------------------
曾担心过：删掉修订后，某点会不会看起来"从未被修订过"从而被报成 `exact`？不会——
删掉某点**全部**修订前，`prune_revisions` 先落一条 ``revision_kind='pruned'`` 标记；
回放读到该标记（且 as_of 早于修剪时点）即返回 `vintage_unavailable`，既不会拿当前值
冒充当年值，也不会把「历史被丢弃」报成一句假的 `absent`。这个方向是可接受的降级；
反过来（把不可知报成已知）才是不能接受的。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional, Sequence

DEFAULT_BATCH_SIZE = 5000


def prune_revisions(
    session,
    *,
    older_than_days: Optional[int] = None,
    granularities: Optional[Sequence[str]] = None,
    include_batch: bool = False,
    dry_run: bool = True,
    batch_size: int = DEFAULT_BATCH_SIZE,
    now: Optional[datetime] = None,
) -> dict:
    """按 ``revised_at`` 删除过旧的单点修订行。

    Input:
      older_than_days —— 保留窗口（天）。**必填才生效**；`None` 表示不清理任何东西。
      granularities —— 只清理这些粒度的修订（如 `("day",)`）。**这是推荐形态**：
        日频序列产出绝大多数修订行，但它们的 as-of 回放价值最低（一天的价格谁也不会
        拿来重放两年）；年/月频序列修订行少、历史价值高。全局 TTL 会把珍贵的年度
        修订一起删掉，只为压掉日频的量——那是拿贵的换便宜的。默认清全部粒度。
      include_batch —— 是否连 `batch` 行一起删（默认否，见模块 docstring）。
      dry_run —— 默认 True，只统计不删。
      batch_size —— 单次 DELETE 的行数上限，避免长事务与长时间持锁。

    Returns: 字典，含
      cutoff —— 早于该时点的行被删；
      candidates —— {overwrite: n, batch: n}（batch 在 include_batch=False 时也会统计，
                   以便看清"被保护而未删"的量）；
      deleted —— 实际删除行数（dry_run 时为 0）；
      kept_batch —— 因 include_batch=False 而未删的 batch 行数；
      dry_run —— 回显本次是否只统计。
    """
    from sqlalchemy import func, tuple_
    from fd_open_data_mcp.models import ObservationRevision

    result = {
        "cutoff": None,
        "candidates": {"overwrite": 0, "batch": 0},
        "deleted": 0,
        "kept_batch": 0,
        "dry_run": bool(dry_run),
        "enabled": older_than_days is not None,
    }
    if older_than_days is None:
        return result  # 未配置 = 不清理。绝不用默认值开始删历史。
    if older_than_days < 0:
        raise ValueError(f"older_than_days must be >= 0, got {older_than_days}")

    base_now = (now or datetime.now(timezone.utc)).replace(tzinfo=None)
    cutoff = base_now - timedelta(days=older_than_days)
    result["cutoff"] = cutoff.isoformat(sep=" ")

    def _q(kind):
        q = session.query(func.count(ObservationRevision.id)).filter(
            ObservationRevision.revised_at < cutoff,
            ObservationRevision.revision_kind == kind,
        )
        if granularities:
            q = q.filter(ObservationRevision.granularity.in_(list(granularities)))
        return q

    counts = {kind: _q(kind).scalar() for kind in ("overwrite", "batch")}
    result["candidates"] = {"overwrite": int(counts["overwrite"]),
                            "batch": int(counts["batch"])}
    if not include_batch:
        result["kept_batch"] = int(counts["batch"])

    if dry_run:
        return result

    kinds = ["overwrite"] + (["batch"] if include_batch else [])
    scope = [ObservationRevision.revised_at < cutoff,
             ObservationRevision.revision_kind.in_(kinds)]
    if granularities:
        scope.append(ObservationRevision.granularity.in_(list(granularities)))
    coord_cols = (
        ObservationRevision.concept_id, ObservationRevision.entity_type,
        ObservationRevision.entity_id, ObservationRevision.date,
        ObservationRevision.granularity, ObservationRevision.source_used,
    )

    marked: set[tuple] = set()
    total = 0
    while True:
        q = (
            session.query(ObservationRevision.id)
            .filter(ObservationRevision.revised_at < cutoff,
                    ObservationRevision.revision_kind.in_(kinds))
        )
        if granularities:
            q = q.filter(ObservationRevision.granularity.in_(list(granularities)))
        ids = [row[0] for row in q.order_by(ObservationRevision.id)
               .limit(batch_size).all()]
        if not ids:
            break
        # 删掉某点**全部**修订前先落 ``pruned`` 标记：否则回放退回 fetched_at，
        # 把「历史已被丢弃」变成一句假的 ``absent``。标记落在坐标上，回放读到它
        # 即返回 ``vintage_unavailable``。
        batch_coords = [
            tuple(r)
            for r in session.query(*coord_cols)
            .filter(ObservationRevision.id.in_(ids)).all()
        ]
        doing = {
            tuple(r[:6]): r[6]
            for r in session.query(*coord_cols, func.count(ObservationRevision.id))
            .filter(tuple_(*coord_cols).in_(batch_coords))
            .filter(*scope)
            .group_by(*coord_cols).all()
        }
        totals = {
            tuple(r[:6]): r[6]
            for r in session.query(*coord_cols, func.count(ObservationRevision.id))
            .filter(tuple_(*coord_cols).in_(batch_coords))
            .group_by(*coord_cols).all()
        }
        for coord in dict.fromkeys(batch_coords):
            if coord in marked:
                continue
            if doing.get(coord, 0) == totals.get(coord, 0):
                session.add(ObservationRevision(
                    concept_id=coord[0], entity_type=coord[1],
                    entity_id=coord[2], date=coord[3],
                    granularity=coord[4], source_used=coord[5],
                    revision_kind="pruned", reason="retention_prune",
                    revised_at=base_now,
                ))
                marked.add(coord)
        total += (
            session.query(ObservationRevision)
            .filter(ObservationRevision.id.in_(ids))
            .delete(synchronize_session=False)
        )
        session.commit()
    result["deleted"] = int(total)
    return result
