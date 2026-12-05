# Tasks

## 1. init 前置 gate

- [x] 1.1 `fd_open_data_mcp/db/migrate_stage.py` 的 `run()`：upgrade 前读 `alembic_version` 得 `db_revisions`、`ScriptDirectory` 构建镜像链、调 `evaluate_schema_gate`。
- [x] 1.2 CURRENT/AHEAD_UNKNOWN → warn（库头修订、链头、跳过原因）后 return，exit 0。
- [x] 1.3 BEHIND/LEDGER_MISSING → 走原 alembic upgrade，行为不变。
- [x] 1.4 读 gate 异常沿原有 fail-closed 路径（engine.dispose）。
- [x] 1.5 gate_msg 自带「not in the alembic chain shipped with this image … newer deployment in a rolling window」。

## 2. 测试

- [x] 2.1 `tests/test_migrate_stage_gate.py::test_ahead_unknown_skips`（mock verdict → AHEAD_UNKNOWN，断言 upgrade 未调用）。
- [x] 2.2 `test_current_skips`（并断言日志不含空串 `schema gate: ;`）。
- [x] 2.3 `test_behind_runs`。
- [x] 2.4 `test_ledger_missing_runs`。
- [x] 2.5 `test_gate_failure_fail_closed`。

## 3. 验收

- [x] 3.1 `openspec validate migrate-schema-gate-head-ahead --strict` 绿。
- [x] 3.2 单测 6 passed；旧实现（origin/main 版 migrate_stage.py）4 failed 2 passed ⇒ 红绿对照成立。
- [x] 3.3 出片后滚动更新时，新 pod 的 init 日志能看到 gate 判定。 — 已验：镜像 sha-5cd4fcb 的真实滚动中 `migrate-schema` init 打出 `schema gate: ; skipping alembic migration (db revisions=['0037_dataflow_steward_v2'], image chain head='0037_dataflow_steward_v2')` 并 exit 0（CURRENT 分支消息为空的小瑕疵已由 sha-71489e2 修掉；安装包内实测该镜像日志为 `schema gate: database already at this image's head '0037_dataflow_steward_v2'; skipping …`）。

## Workflow follow-up

- 依赖：`evaluate_schema_gate` 同包已有，不需新依赖。
- 归档前跑 `openspec validate migrate-schema-gate-head-ahead --strict`。