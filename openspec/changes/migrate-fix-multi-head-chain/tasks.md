# Tasks

> 基线：`origin/main` tip `dba5467`（38 revisions）；worktree `/tmp/odm-multihead`，分支 `integrate/fix-multi-head-chain`。本 change 本轮只出提案与审计文档，实现项全部未勾；不改 `alembic/versions/*.py`、运行时代码与测试。
> 现状证据：`alembic heads` → `0037_dataflow_steward_v2 (head)`；链测试 `4 passed, 1 skipped`（skip 为空库 PG 集成例，端口不可达），留档 `/tmp/odm-multihead-evidence/origin-main-chain-green.txt`；历史 `ff0b193` 红输出留档 `/tmp/odm-multihead-evidence/ff0b193-chain-red.txt`。

## 1. 拓扑审计

- [ ] 1.1 记录当前链 head / root / 分叉点 / 合并点清单：revision + 文件名 + `down_revision` path:line，与 `design.md` Context 表一致。复核命令：`alembic heads`；AST 扫描 `alembic/versions/*.py` 解析 `revision` 与 `down_revision`（tuple 多父展开）；真输出留档。
- [ ] 1.2 归档历史三 head 红的根因归类：解析假头（tuple `down_revision` 未展开）vs 真实分叉。附 `ff0b193` 红输出（heads=`['0030_revision_kind_pruned','0032_provider_plane','0035_policy_runs_single_flight']`，`test_migration_chain.py:101`）与 `origin/main` 绿输出对照。

## 2. 链收口（条件性，仅在守卫报出真实分叉时执行）

- [ ] 2.1 出现真实第二 head / 悬空 `down_revision` / 未引用叶时，按 `design.md` D3 主选串行化（侧分支挂到主分支末端）或备选补合并点。每条被重挂修订留痕：旧 `down_revision`、新 `down_revision`、依据、与相邻修订的 DDL 依赖核对结果。
- [ ] 2.2 确认 `0030_revision_kind_pruned` 的 PG 检查约束变更（`observation_revisions.ck_obs_revision_kind` 放开 `'pruned'`）保留在链内，不被剪枝；其 upgrade/downgrade 行为与 `design.md` D2 一致。

## 3. 已部署环境安全

- [ ] 3.1 落地前采集各环境（生产 / 测试）当前 `alembic_version`；确认两条分支 DDL 均已应用；再前滚到单 head。源码拓扑调整不写账本。
- [ ] 3.2 回滚守卫：不执行 DB downgrade（`0002_sem_obs_source_aware_key` downgrade 在 PG 方言 lossy）；回滚路径 = 重部署上一镜像，lossy downgrade 清单附入发布单。

## 4. 验收判据

- [ ] 4.1 `pytest tests/test_migration_chain.py::test_chain_is_linear_and_reaches_a_single_head -v -p no:cacheprovider` 绿；heads 集合长度 1。
- [ ] 4.2 空库 `alembic upgrade head` 到链顶；`alembic_version` 落链头修订，无 `Can't locate revision` / 多 head 歧义报错。
- [ ] 4.3 `alembic check` 无 model / revision drift。
- [ ] 4.4 `python scripts/check_vocabulary_conformance.py` 通过；`pytest tests/test_vocabulary_conformance.py -v` 绿。
- [ ] 4.5 反向自证：临时 `versions/` 副本内造出两条不可达叶，链测试按预期变红；构造法与红输出留档；夹具不进真实链。
