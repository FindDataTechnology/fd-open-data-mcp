# migrate-schema-gate Specification

## Purpose
init 容器的迁移阶段在「数据库 alembic 版本领先本镜像链」时跳过迁移并告警，而非崩溃循环。这是 schema gate 判定在 init 层的复用，让部署镜像落后于 DB 不再把新 pod 钉死。

## Requirements

### Requirement: init 迁移阶段先判 gate 再跑 alembic

部署 init 容器（`python -m fd_open_data_mcp.db.migrate_stage`）在调用 `alembic upgrade head` 之前 SHALL 先读取数据库 `alembic_version` 表，与本镜像携带的迁移链比对。判定逻辑 SHALL 复用 `fd_open_data_mcp/db/__init__.py` 的 `evaluate_schema_gate()`（同一判据，不另起一套）。

比对结果决定分支：

- **CURRENT**（库头在链内且 == 链头）→ 跳过迁移，exit 0（幂等，与原来行为一致）。
- **AHEAD_UNKNOWN**（库头含本镜像链之外的修订）→ **跳过迁移**，记录含库头修订名与镜像链头的警告，exit 0。不跑 alembic。
- **BEHIND / LEDGER_MISSING**（库头缺失或低于链头）→ 照常 `alembic upgrade head`（原来的行为不变）。
- **gate 读取失败**（DB 不可达等）→ 与原来一致 fail-closed，exit 1。

#### Scenario: 库头领先本镜像链时 init 不炸

- **WHEN** DB 的 `alembic_version` 为 `0035_policy_runs_single_flight`，而本镜像链只到 `0034_obs_first_seen_at`
- **THEN** init 跳过 alembic，记录一条 `AHEAD_UNKNOWN` 警告（含 `0035_policy_runs_single_flight` 与链头 `0034_obs_first_seen_at`），exit 0，init 容器 Completed，pod 正常启动

#### Scenario: 库头 == 链头时幂等

- **WHEN** DB 的 `alembic_version` 为 `0034_obs_first_seen_at`，镜像链头也是 `0034_obs_first_seen_at`
- **THEN** init 跳过 alembic，exit 0（与引入本能力前行为一致）

#### Scenario: 库头低于链头时照常迁移

- **WHEN** DB 的 `alembic_version` 为 `0033_concept_family_integrity`，镜像链头为 `0034_obs_first_seen_at`
- **THEN** init 执行 `alembic upgrade head`，把库推到 0034，行为与原逐字节一致

#### Scenario: DB 不可达时 fail-closed

- **WHEN** `alembic_version` 表读不到（DB 不可达）
- **THEN** init 报相应错误并 exit 1，pod 不启动

### Requirement: init 的 AHEAD_UNKNOWN 警告可在日志中找到

init 跳过时 SHALL 在 stderr 记录一条含「库头修订名」「本镜像链头」「跳过原因」的 warning，使运维能从 init 日志直接判断「这不是新故障，是镜像落后」。

#### Scenario: 警告文本含判定依据

- **WHEN** 库头 `0035_policy_runs_single_flight` 不在镜像链内
- **THEN** init 日志出现含 `0035_policy_runs_single_flight` 与 `0034_obs_first_seen_at`（链头）的 warning，且 exit 0
