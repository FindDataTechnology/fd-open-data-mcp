# Proposal

## Why

`migrate_stage`（init 容器跑的迁移脚本）是 `alembic upgrade head` 的裸调用，没有「库头领先本镜像」的分支。当 DB 的 `alembic_version` 比部署镜像的链头新（典型场景：并行会话从一个更新过的分支部署过、之后主线又回滚；或迁移文件入仓后旧镜像还在跑），alembic 报 `Can't locate revision identified by '<rev>'` → init 容器 exit 1 → pod 卡 `Init:Error` 无限重启 → 滚动更新卡死。

这已是**第三次同型事故**（2026-11-10 的 0018、2026-11-16 的 0024、2026-12-05 的 0035）。前两次靠「前进镜像」修好，第四次还会来。

应用容器侧已经有 `evaluate_schema_gate()`（`fd_open_data_mcp/db/__init__.py`），它给出 `AHEAD_UNKNOWN` 判定并放行启动。init 容器没有复用同一判据——这就是缺口。

## What Changes

- `migrate_stage.run()` 在 `alembic upgrade head` 之前先调用 `evaluate_schema_gate()` 读 `alembic_version` 表，与本镜像链比对：
  - `CURRENT` → 已到链头，跳过（幂等，exit 0）。
  - `AHEAD_UNKNOWN` → 库头在链外（领先），**跳过迁移、记录警告、exit 0**（DB 已经由更新的部署迁过，旧代码不需要新结构）。
  - `BEHIND` / `LEDGER_MISSING` → 照常 `alembic upgrade head`（原来的行为不变）。
  - `gate` 本身失败（DB 不可达等）→ 与原来一样 fail-closed。
- 不需要新增 spec 文件：行为契约收进现有 `database-adapter` 能力（已有迁移阶段行为），或新建 `migrate-schema-gate`。
- 负例自证：构造「DB 在 0035、镜像链只到 0034」的测试，断言 init 跳过且 exit 0。

## Capabilities

### New Capabilities

- `migrate-schema-gate`: init 容器迁移阶段在「库头领先本镜像链」时跳过迁移并告警，而非 CrashLoop。

### Modified Capabilities

（无——这是新行为契约，不改既有条款。）

## Impact

- **新/改代码**：`fd_open_data_mcp/db/migrate_stage.py`（`run()` 加前置 gate）。
- **数据**：无。`alembic_version` 表不变；只是 init 的行为从「必跑」变成「先判再跑」。
- **安全**：`AHEAD_UNKNOWN` 分支只跳过、不修改 schema；DB 仍由应用容器的 schema gate 把关。
- **兼容**：对正常情况（库头 == 链头 或 库头 < 链头）行为逐字节不变；只改变了「库头领先」这一种以前必炸的路径。
- **依赖**：无新增。`evaluate_schema_gate` 同包已有。

## Assumptions / Non-Goals

- **非目标**：不改 `alembic upgrade head` 本身；不改动应用容器的 schema gate；不处理「库头低于镜像需要的列」的运行时兼容（那是应用代码的事）。
- **前提**：`evaluate_schema_gate` 的判定语义（`AHEAD_UNKNOWN` = 库头在链外但属于滚动窗口）已被应用容器侧验证三年。