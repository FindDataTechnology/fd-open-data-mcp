# Tasks

## 1. init 前置 gate

- [ ] 1.1 `fd_open_data_mcp/db/migrate_stage.py` 的 `run()`：在 `alembic upgrade head` 之前，读 `alembic_version` 表得到 `db_revisions`；加载本镜像链 `chain`（用 alembic `ScriptDirectory` 或 `_resolve_alembic_dir` + 拓扑排序）；调用 `evaluate_schema_gate(db_revisions, chain)`。
- [ ] 1.2 `verdict == CURRENT or AHEAD_UNKNOWN` → log warning（含库头修订名、链头、跳过原因），`return`（跳过 alembic），exit 0。
- [ ] 1.3 `verdict == BEHIND or LEDGER_MISSING` → 走原有 `alembic upgrade head` 路径，行为不变。
- [ ] 1.4 gate 读取异常（DB 不可达等）→ fail-closed，exit 1（与原行为一致）。
- [ ] 1.5 警告文本含 `AHEAD_UNKNOWN` 语义说明（库头在镜像链外，属于滚动窗口领先，不需迁移）。

## 2. 测试

- [ ] 2.1 单元测试（`tests/test_migrate_stage_gate.py`）：构造 `db_revisions=[0035]`、`chain=[0018..0034]` → 断言 init 跳过并 exit 0，且 stderr 含 `0035` 与 `0034`。
- [ ] 2.2 `db_revisions=[0034]`、`chain=[0018..0034]`（CURRENT）→ 跳过、exit 0。
- [ ] 2.3 `db_revisions=[0033]`、`chain=[0018..0034]`（BEHIND）→ 跑 alembic、exit 0。
- [ ] 2.4 `db_revisions=[]`（LEDGER_MISSING）→ 跑 alembic、exit 0。
- [ ] 2.5 DB 不可达 → exit 1。

## 3. 验收

- [ ] 3.1 `openspec validate migrate-schema-gate-head-ahead --strict` 绿。
- [ ] 3.2 本地 `python -m fd_open_data_mcp.db.migrate_stage` 在构造的「库头领先」假 DB 上 exit 0 且日志含 warning（手动或脚本验证）。
- [ ] 3.3 出片后滚动更新时，新 pod 的 init 日志能看到 gate 判定（真实验证，需改镜像 tag 并看 init log）。

## Workflow follow-up

- 依赖：`evaluate_schema_gate` 同包已有，不需新依赖。
- 归档前跑 `openspec validate migrate-schema-gate-head-ahead --strict`。