# Design

## Context

基线：`origin/main` tip `dba5467`，`alembic/versions/` 共 38 条修订。拓扑审计（AST 解析 `revision` / `down_revision`，tuple 合并点按多父展开）结果：**单 head、单 root、一处分叉、一个合并点、无悬空引用**。

```
0001_schema_baseline → … → 0028_crawl_result_rows → 0029_data_flows
                                                        ├─ 0030_data_flow_deliveries → 0031_data_flow_delivery_initiator → 0032_provider_plane ─┐
                                                        └─ 0030_revision_kind_pruned ────────────────────────────────────────────────────────┴─ 0033_concept_family_integrity (merge) → 0034_obs_first_seen_at → 0035_policy_runs_single_flight → 0036_edge_key_provider_binding → 0037_dataflow_steward_v2
```

### 拓扑清单（revision / 文件:行 / down_revision）

| 角色 | revision | 文件:行 | down_revision |
|---|---|---|---|
| root | `0001_schema_baseline` | `alembic/versions/0001_schema_baseline.py:33-34` | `None` |
| fork | `0029_data_flows` | `alembic/versions/0029_data_flows.py:14-15` | `0028_crawl_result_rows` |
| 分支 A | `0030_data_flow_deliveries` | `alembic/versions/0030_data_flow_deliveries.py:16-17` | `0029_data_flows` |
| 分支 B | `0030_revision_kind_pruned` | `alembic/versions/0030_revision_kind_pruned.py:14-15` | `0029_data_flows` |
| 分支 A 续 | `0031_data_flow_delivery_initiator` | `alembic/versions/0031_data_flow_delivery_initiator.py:16-17` | `0030_data_flow_deliveries` |
| 分支 A 续 | `0032_provider_plane` | `alembic/versions/0032_provider_plane.py:12-13` | `0031_data_flow_delivery_initiator` |
| merge | `0033_concept_family_integrity` | `alembic/versions/0033_concept_family_integrity.py:27,30` | `("0032_provider_plane", "0030_revision_kind_pruned")` |
| 主链续 | `0034_obs_first_seen_at` | `alembic/versions/0034_obs_first_seen_at.py:18-19` | `0033_concept_family_integrity` |
| 主链续 | `0035_policy_runs_single_flight` | `alembic/versions/0035_policy_runs_single_flight.py:17-18` | `0034_obs_first_seen_at` |
| 主链续 | `0036_edge_key_provider_binding` | `alembic/versions/0036_edge_key_provider_binding.py:12-13` | `0035_policy_runs_single_flight` |
| head | `0037_dataflow_steward_v2` | `alembic/versions/0037_dataflow_steward_v2.py:18-19` | `0036_edge_key_provider_binding` |

### 历史三 head 红的根因归类

- 红基线：`ff0b193`，`test_migration_chain.py:101` 断言 `expected exactly one head, got ['0030_revision_kind_pruned', '0032_provider_plane', '0035_policy_runs_single_flight']`（证据 `/tmp/odm-multihead-evidence/ff0b193-chain-red.txt`）。
- 根因：旧 `_revision_meta` 只把 `ast.Constant` 记为 `down_revision`；合并点 `0033` 的 tuple 表达式未被解析，两个父节点 `0030_revision_kind_pruned`、`0032_provider_plane` 落入「未引用」集合被算成假 head；第三个「head」`0035` 是当时链尾（`origin/main` 上已续到 `0036 → 0037`）。
- 修复：`origin/main` 测试已补 tuple 分支（`test_migration_chain.py:58-61` 解析、`:102-110` 多父展开），同套拓扑在新解析下为单 head（证据 `/tmp/odm-multihead-evidence/origin-main-chain-green.txt`，`alembic heads` 输出 `0037_dataflow_steward_v2 (head)`）。
- 与派单侦察快照的两处差异：① 快照 head 列 `0030/0032/0035` 来自 `ff0b193` 旧基线；`origin/main` 上链尾为 `0037`，`0035` 已续 `0036→0037`。② 侦察所称「第二根 `0033`」实为合并点 tuple 节点，不是 root；全链唯一 root 是 `0001_schema_baseline`。

## Goals / Non-Goals

**Goals**

- 把当前链拓扑审计结论与 path:line 依据落档，后续合入修订时可对照。
- 固化单 head 守卫：分叉必须经合并点收口，不出现第二根、悬空 `down_revision` 或未引用叶。
- 给出真实分叉出现时可执行的线性化 / 补合并点方案，以及已部署库的前滚与回滚守卫。

**Non-Goals**

- 本轮不改 `alembic/versions/*.py`、运行时代码、测试实现。
- 不剪除或重写 `0030_revision_kind_pruned`；不做 DB downgrade。
- 不连生产库、不推镜像、不归档本 change。

## Decisions

### D1 — 保留合并点形状，不做线性化

`0033_concept_family_integrity` 的 tuple `down_revision` 是 alembic 合法合并节点：两条并行分支在此收口后回到单链。`alembic heads` 与链测试均确认单 head `0037`。当前无第二 head，不需要重挂任何 `down_revision`。

### D2 — `0030_revision_kind_pruned` 保留在主链，不剪枝

该修订带真实 PG schema 变更：`0030_revision_kind_pruned.py:20-29` 把 `observation_revisions.ck_obs_revision_kind` 约束放开到允许 `'pruned'`；`:32-41` downgrade 还原旧约束（仅 PG，sqlite no-op）。剪枝会丢掉这条约束收口。它作为分支 B 经 `0033` 并入主链，位置正确。

### D3 — 真实分叉出现时的收口方案（条件性，本轮不执行）

若未来守卫报出**真实**第二 head（排除解析假头）：

- **主选 D3.1 串行化**：把侧分支修订按依赖顺序挂到主分支末端。以当前分叉为例，若要消除分支 B，`0030_revision_kind_pruned.down_revision` 由 `0029_data_flows` 改为 `0032_provider_plane`，使其排在主分支 A 之后；前提是两分支 DDL 无互斥依赖——已核：分支 A 改 data flow deliveries 表结构，分支 B 改 observation_revisions 检查约束，互不依赖，串行顺序不产生列/约束冲突。
- **备选 D3.2 补合并点**：保留并行形状，新增或修正合并点 tuple，确保两条父链都被 `down_revision` 引用，不留未引用叶。
- 每条被重挂修订必须留痕：旧 `down_revision`、新 `down_revision`、依据、以及与相邻修订的 DDL 依赖核对结果。

### D4 — 已部署环境安全前滚与账本守卫

- `down_revision` 调整只改源码拓扑，**不写 `alembic_version` 账本**；已部署库记录的修订号不因源码重挂而改变。
- 落地前先采集各环境（生产 / 测试）当前 `alembic_version`；确认两条分支的 DDL 在该库上均已应用，再前滚到单 head。
- 回滚守卫：不执行 DB downgrade。`0002_sem_obs_source_aware_key` 的 `downgrade()` 在 PG 方言 `raise NotImplementedError`（lossy）；回滚路径 = 重部署上一镜像，手工回滚参照 `docs/migrations-archive/007_multi_source_observations.rollback.sql`。

### D5 — 反向自证夹具（设计层，不改链）

链守卫要能对多 head 变红：在临时 `versions/` 副本中加入一条无子女的叶修订（`down_revision` 指向现有叶且后续无人引用它），或复制出一条未被任何 `down_revision` 引用的分支；守卫的 heads 集合应 >1 并失败。夹具只在临时副本/测试层构造，不进真实链。

## Open Questions

- 新修订合入时由谁补合并点：建议在链守卫 CI 中对「分叉未收口」给出可读报错，提示需新增合并节点，而不是只报多 head。
