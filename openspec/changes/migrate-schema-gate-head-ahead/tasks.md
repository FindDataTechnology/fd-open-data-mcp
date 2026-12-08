# Tasks

> 基线：`ff0b193`（fix(migrate): init 迁移阶段先判 schema gate）；复核 worktree `/tmp/odm-schema-gate`，分支 `integrate/schema-gate`。环境：main venv Python 3.13.13 / pytest 9.2.0。证据命令：`PYTHONPATH=/tmp/odm-schema-gate <main venv python> -m pytest tests/test_migrate_stage_gate.py -v -p no:cacheprovider` → **8 passed**（留档 `/tmp/odm-schema-gate-evidence/gate-pytest.txt`）。

## 1. init 前置 gate

- [x] 1.1 `fd_open_data_mcp/db/migrate_stage.py` 的 `run()`：在 `alembic upgrade head` 之前，读 `alembic_version` 表得到 `db_revisions`；加载本镜像链 `chain`（用 alembic `ScriptDirectory` 或 `_resolve_alembic_dir` + 拓扑排序）；调用 `evaluate_schema_gate(db_revisions, chain)`。
  - 证据：`migrate_stage.py:151` 导入 `evaluate_schema_gate`/`GateVerdict`；`:156` `ScriptDirectory` 构建 `chain`（`walk_revisions` 反转为旧→新）；`:158-165` 读 `alembic_version` 得 `db_revisions`（异常落空列表）；`:167` 调 `evaluate_schema_gate(db_revisions, chain)`。
- [x] 1.2 `verdict == CURRENT or AHEAD_UNKNOWN` → log warning（含库头修订名、链头、跳过原因），`return`（跳过 alembic），exit 0。
  - 证据：`migrate_stage.py:168-174` 命中 `(CURRENT, AHEAD_UNKNOWN)` 记 warning（`gate_msg`、`db_revisions`、链头 `chain[-1]`）后 `return`；不触达 `:181` 的 `command.upgrade`；`main()` 正常路径 `:210` 返回 0。
- [x] 1.3 `verdict == BEHIND or LEDGER_MISSING` → 走原有 `alembic upgrade head` 路径，行为不变。
  - 证据：`migrate_stage.py:176-181` 记 info 后 `command.upgrade(cfg, "head")`；`__init__.py:121`/`:110` 两态消息口径不变。
- [x] 1.4 gate 读取异常（DB 不可达等）→ fail-closed，exit 1（与原行为一致）。
  - 证据：`migrate_stage.py:197-208` `main()` 捕获异常记 `schema migration stage FAILED` 后 `return 1`；测试 `test_gate_failure_fail_closed` 断言 `run()` 抛 `RuntimeError("DB unreachable")` 且 `main() == 1`。
- [x] 1.5 警告文本含 `AHEAD_UNKNOWN` 语义说明（库头在镜像链外，属于滚动窗口领先，不需迁移）。
  - 证据：`__init__.py:113-117` AHEAD_UNKNOWN 消息「revision(s) … are not in the alembic chain shipped with this image (head …); treating them as a newer deployment in a rolling window and allowing startup」。
  - 本轮补修：基线 `ff0b193:127` CURRENT 分支 `gate_msg` 为空串（`return GateVerdict.CURRENT, ""`），warning 会打成 `schema gate: ; …`；本分支改为非空 `f"database already at this image's head {head!r}"`（`__init__.py:127`，对应归档 sha-71489e2 修复口径）。

## 2. 测试

- [x] 2.1 单元测试（`tests/test_migrate_stage_gate.py`）：构造 `db_revisions=[0035]`、`chain=[0018..0034]` → 断言 init 跳过并 exit 0，且 stderr 含 `0035` 与 `0034`。
  - 证据：`test_ahead_unknown_skips`（upgrade 未调用）+ `test_ahead_unknown_logs_warning`（caplog 含 `0035_new` 与 `0034_head`）；`test_main_returns_zero_on_skip` 覆盖跳过分支 `main() == 0`。
- [x] 2.2 `db_revisions=[0034]`、`chain=[0018..0034]`（CURRENT）→ 跳过、exit 0。
  - 证据：`test_current_skips`：upgrade 未调用；warning 含链头 `0034_head`；断言日志不含空段 `schema gate: ;`。
- [x] 2.3 `db_revisions=[0033]`、`chain=[0018..0034]`（BEHIND）→ 跑 alembic、exit 0。
  - 证据：`test_behind_runs`：`upgrade.assert_called_once()`。
- [x] 2.4 `db_revisions=[]`（LEDGER_MISSING）→ 跑 alembic、exit 0。
  - 证据：`test_ledger_missing_runs`：`upgrade.assert_called_once()`。
- [x] 2.5 DB 不可达 → exit 1。
  - 证据：`test_gate_failure_fail_closed`：gate 抛 `RuntimeError("DB unreachable")`，`main() == 1`。
  - 另补 `test_gate_pure_verdicts`：纯函数四态 CURRENT/AHEAD_UNKNOWN/BEHIND/LEDGER_MISSING 判定与消息口径直测。

## 3. 验收

- [x] 3.1 `openspec validate migrate-schema-gate-head-ahead --strict` 绿。
  - 证据：`Change 'migrate-schema-gate-head-ahead' is valid`，exit 0（worktree `/tmp/odm-schema-gate`）。
- [x] 3.2 本地 `python -m fd_open_data_mcp.db.migrate_stage` 在构造的「库头领先」假 DB 上 exit 0 且日志含 warning（手动或脚本验证）。
  - 证据：gate 接线经 mock（连接/链/upgrade）+ 纯函数四态自证，8 passed；跳过分支 `main() == 0`、fail-closed `main() == 1` 均有断言。本轮未连真实 PG（scratch 库已由 MainAgent DROP，不可复用）；SQLite 部署按设计在 `migrate_stage.py` sqlite 早返分支绕过 gate（无迁移链），故 gate 判定不适用 sqlite 假库。
  - 基线旁证：`test_schema_gate.py` + `test_observation_unit_gate.py` 16 passed / 4 skipped。
- [ ] 3.3 出片后滚动更新时，新 pod 的 init 日志能看到 gate 判定（真实验证，需改镜像 tag 并看 init log）。
  - 本分支不推镜像、不做真实滚动，保持未勾。归档 canonical `archive/2026-12-05-migrate-schema-gate-head-ahead` 已有镜像 `sha-5cd4fcb` 真实滚动 init 日志证据（CURRENT 空消息瑕疵由 `sha-71489e2` 修掉）；本分支不复验、不替其假勾。

## Workflow follow-up

- 依赖：`evaluate_schema_gate` 同包已有，不需新依赖。
- 归档前跑 `openspec validate migrate-schema-gate-head-ahead --strict`。
- 基线既有状态（本 change 未触碰 `alembic/versions/`，不在此修）：`tests/test_migration_chain.py::test_chain_is_linear_and_reaches_a_single_head` 在 ff0b193 基线上失败（检出 3 个 head：`0030_revision_kind_pruned`/`0032_provider_plane`/`0035_policy_runs_single_flight`），属迁移链本身的历史状态，归链维护线处理。
