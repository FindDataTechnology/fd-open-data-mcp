# Design

## Context

`migrate_stage.run()`（`fd_open_data_mcp/db/migrate_stage.py`）在取得 advisory lock 后直接 `alembic upgrade head`（`command.upgrade(cfg, "head")`），没有读 DB 当前版本、没有判断是否领先。应用容器侧的 `evaluate_schema_gate()`（`fd_open_data_mcp/db/__init__.py`）已有完整判定：`CURRENT` / `BEHIND` / `AHEAD_UNKNOWN` / `LEDGER_MISSING` 四态，且 `AHEAD_UNKNOWN` 在应用侧已被用作「滚动窗口里新部署领先」的放行判据三年。

两者分离是历史原因：init 容器是纯脚本，不 import 应用模块；应用 gate 在启动时再判一次。两者应该有同一判据，但 init 现在没有。

## Goals / Non-Goals

**Goals**

- init 在「库头领先本镜像链」时跳过迁移、exit 0，不再 CrashLoop。
- 判据与应用容器一致（同一函数，不另起一套）。
- 正常情况（库头等于或低于链头）行为逐字节不变。

**Non-Goals**

- 不改 `alembic upgrade head` 本身。
- 不处理「库头高于链头但应用代码需要该结构」的运行时兼容——那是应用代码的事，init 只负责「不炸」。
- 不自动回滚 DB 版本。

## Decisions

### D1 — 复用 `evaluate_schema_gate()`，不重写判定

`evaluate_schema_gate(db_revisions, chain)` 是纯函数，已被应用容器侧用三年。init 在 `run()` 开头：

```
1. 读 alembic_version 表 → db_revisions (list[str])
2. 加载本镜像链 → chain (list[str]，来自 _resolve_alembic_dir + alembic.script)
3. verdict, msg = evaluate_schema_gate(db_revisions, chain)
4. CURRENT / AHEAD_UNKNOWN → log warning, return (skip)
5. BEHIND / LEDGER_MISSING → 跑 alembic upgrade head（原有路径）
6. gate 读取异常 → fail-closed, exit 1
```

`evaluate_schema_gate` 返回 `(GateVerdict, str)`，init 直接消费。不在 init 里重新实现判定逻辑。

### D2 — chain 从 `_resolve_alembic_dir()` + alembic 脚本目录加载

`_resolve_alembic_dir()` 已有（init 里也用它定位 alembic 目录）。链可以从 alembic 的 `ScriptDirectory` 拿：`from alembic.script import ScriptDirectory; sd = ScriptDirectory.from_config(cfg); chain = [r.revision for r in ...]`。或者更简单：从 `alembic/versions/*.py` 的 `revision` 字段按 `down_revision` 拓扑排序。两种都行；D1 已说明用 `evaluate_schema_gate` 的 `chain` 参数，链来源由 init 自己解决。

实现时用 alembic 的 `ScriptDirectory.get_heads()` + 反向遍历最稳（alembic 自己知道链）。

### D3 — AHEAD_UNKNOWN 跳过不是「放行」，是「不再需要」

这与「跳过迁移后仍可能有应用代码访问不到新列」不同。`AHEAD_UNKNOWN` 的语义是：DB 已经由某个更新的部署迁过，而本镜像的代码不需要那些新结构（它还没写那些列的代码）。所以跳过是安全的——应用容器的 schema gate 会在启动时再判一次，那时如果应用代码需要新结构，它会拒绝启动并报 `BEHIND`。

init 的 job 只是「不炸」；真正的兼容性在应用层。

## Risks / Trade-offs

- **判定误判** → `evaluate_schema_gate` 已被应用侧验证三年，误判概率低；即便误判，也只是 init 跳过，应用 gate 会兜底。
- **chain 加载失败** → alembic 目录解析失败时 fail-closed（与原行为一致），不会静默通过。
- **DB 表读不到** → `evaluate_schema_gate` 返回 `LEDGER_MISSING`，init 走原路径 `alembic upgrade head`（会建表），行为不变。

## Migration

无数据迁移。纯 init 行为变更：新 pod 先判 gate 再迁移；旧 pod 不受影响（已启动的不重跑 init）。出片后滚动更新期间，新 pod 先判 gate，旧的仍按原行为——只要新镜像含本 fix，AHEAD_UNKNOWN 不再炸。

## Open Questions

无。