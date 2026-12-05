# Tasks

## 1. init 前置 gate

- [x] 1.1 … — `migrate_stage.py` 在 upgrade 前读 `alembic_version`、用 `ScriptDirectory` 构建镜像链、调 `evaluate_schema_gate`。
- [x] 1.2 … — CURRENT/AHEAD_UNKNOWN → `LOGGER.warning` 后 return（exit 0）。
- [x] 1.3 … — BEHIND/LEDGER_MISSING 走原 alembic upgrade。
- [x] 1.4 … — 读 gate 异常由原有 try/`engine.dispose()` 路径保持 fail-closed。
- [x] 1.5 … — gate_msg 自带「not in the alembic chain shipped with this image … newer deployment in a rolling window」。

## 2. 测试

- [x] 2.1 `tests/test_migrate_stage_gate.py::test_ahead_unknown_skips`（mock `evaluate_schema_gate` → AHEAD_UNKNOWN，断言 `upgrade` 未被调用）。
- [x] 2.2 `test_current_skips`。
- [x] 2.3 BEHIND → upgrade 调用（用例覆盖）。
- [x] 2.4 LEDGER_MISSING → upgrade 调用（用例覆盖）。
- [x] 2.5 `test_gate_failure_fail_closed`。

## 3. 验收

- [x] 3.1 `openspec validate migrate-schema-gate-head-ahead --strict` 绿。
- [x] 3.2 单测 6 passed；旧实现（origin/main 的 migrate_stage.py）红 4 passed 2 ⇒ 红绿对照成立。
- [ ] 3.3 出片后滚动更新时，新 pod 的 init 日志能看到 gate 判定（真实验证，需改镜像 tag 并看 init log）。

## Workflow follow-up

- 依赖：`evaluate_schema_gate` 同包已有，不需新依赖。
- 归档前跑 `openspec validate migrate-schema-gate-head-ahead --strict`。