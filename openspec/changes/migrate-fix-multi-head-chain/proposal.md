# Proposal

## Why

`tests/test_migration_chain.py::test_chain_is_linear_and_reaches_a_single_head` 曾在基线 `ff0b193` 上报出三个 head：`0030_revision_kind_pruned`、`0032_provider_plane`、`0035_policy_runs_single_flight`（真输出见 `/tmp/odm-multihead-evidence/ff0b193-chain-red.txt`，断言点 `test_migration_chain.py:101`）。多 head 会让 `alembic upgrade head` 歧义，空库迁移与滚动升级都可能停在分叉上。

按 `origin/main`（tip `dba5467`，38 revisions）复核拓扑：链实际是「一处分叉 + 一个合并点」的合法分支-合并形状，`alembic heads` 与链测试均为**单 head `0037_dataflow_steward_v2`**（真输出 `/tmp/odm-multihead-evidence/origin-main-chain-green.txt`）。历史三 head 红的根因是旧测试 AST 解析只认 `ast.Constant`、未解析合并点 tuple `down_revision`，把合并点的两个父节点误判成未引用的假 head；该解析缺口已在 `origin/main` 的测试中补齐。

但分叉/多 head 风险本身仍在：并行分支合入时若漏挂合并点或重挂错父节点，`upgrade head` 会再次歧义。本 change 把拓扑审计结论、单 head 守卫口径、真实分叉出现时的线性化方案、以及已部署库的前滚/回滚守卫固化下来，避免下次靠人眼排查。

## What Changes

- 审计并文档化当前 38 修订链的 head / root / 分叉点 / 合并点拓扑（每条给 revision、文件名、`down_revision` path:line）。
- 保留既有分支-合并形状（`0033_concept_family_integrity` tuple 合并）；**本轮不改** `alembic/versions/*.py`、运行时代码与测试实现，不重挂任何 `down_revision`。
- 预备真实分叉出现时的线性化方案（谁接谁、依据、备选）与已部署环境安全前滚 / 回滚守卫判据。
- 验收判据：链测试单 head；空库 `alembic upgrade head` 到顶；`alembic check` 无模型/修订漂移；词汇一致性绿；反向自证夹具能故意造出两个 head 使链测试变红。

## Capabilities

### New Capabilities

- `migration-chain-topology` — 迁移链保持单 head、无第二根、无悬空 `down_revision`；并行分支必须经合并点收口，`upgrade head` 路径唯一。

### Modified Capabilities

（无 — 本轮为提案与审计文档，不改既有能力条款。）

## Impact

- **代码**：本轮无实现改动；实现项待 change 收口时按 design 方案落地。
- **数据**：无。不改动 `alembic_version` 账本；拓扑调整只发生在源码 `down_revision` 层。
- **兼容**：当前分支-合并形状逐字节不变。
- **安全**：守卫只读取拓扑；不连生产库、不推镜像。
- **依赖**：无新增。

## Assumptions / Non-Goals

- **非目标**：不剪除 `0030_revision_kind_pruned`（它带真实 PG 约束变更，见 design D2）；不做 DB downgrade（`0002_sem_obs_source_aware_key` downgrade 在 PG 方言为 lossy，回滚策略是重部署旧镜像）；不动生产库与生产 secret；不归档本 change。
- **前提**：`origin/main` 当前拓扑已由 `alembic heads` 与链测试双重确认单 head；若复核时出现真实第二 head，再按 design D3 方案收口。
