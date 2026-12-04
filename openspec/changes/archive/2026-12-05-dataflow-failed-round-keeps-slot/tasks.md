# Tasks

## 1. 区分 attempt 与 success

1. [x] 1.1 `DataFlow` 模型增 `last_attempt_at`（每次回合开始即记）与保留 `last_run_at`（**成功**才推进）；migration 幂等，旧行 null。
1. [x] 1.2 `run_data_flow_round`：`last_attempt_at = now` 在开头记；`last_run_at = now` **只在 `last_outcome == "ok"`（或 `partial`？见 1.3）时**推进。`refresh_failed`/`no_reader`/`nothing_delivered` **不**推进 `last_run_at`。
1. [x] 1.3 明确哪些 outcome 算「成功推进 cadence」：`ok` 推进；`partial`（有送达但看板失败）建议推进（数据到了）；`nothing_delivered`/`refresh_failed`/`no_reader` 不推进（需重试）。写成显式集合。

## 2. is_due 基于成功 + 失败退避

1. [x] 2.1 `is_due` 改用 `last_run_at`（成功）判到期；`last_run_at is None` 仍立即到期。
1. [x] 2.2 失败后退避：若 `last_attempt_at` 在退避窗口内（如 5/15/60min 递增，封顶到下一 cadence）→ 不再发；窗口外 → 允许重试。避免「不推进 last_run_at」导致每 15min tick 热跑。
1. [x] 2.3 连续失败计数（如 `consecutive_failures`），达阈值处置为 `failing` 供读面显。

## 3. 漏跑留痕

1. [x] 3.1 `is_due`/reconcile 计算 `missed`：`elapsed > 2×interval` 时累加漏跑轮数（`floor(elapsed/interval) - 1`），记 `missed`/`last_missed_at`。
1. [x] 3.2 恢复后补跑最近一轮（不无限补积压）；读面/通知显式报「错过 N 轮（截至 …）」。
1. [x] 3.3 （可选）`daily`/`weekly` 锚定目标时刻，消除固定间隔漂移；若本批过大单列。

## 4. 读面

1. [x] 4.1 `toDict` 增 `last_attempt_at`/`missed`/`consecutive_failures`（及 `next_due_at` 若可算）；owner 能看「上次尝试/上次成功/中断失败数/错过轮次」。

## 5. 验收与负例

1. [x] 5.1 单测：`daily` flow 一轮 `refresh_failed` → `last_run_at` 不动、`last_attempt_at` 前进；退避窗口后 `is_due` 真可重试；成功一轮后 `last_run_at` 推进、按 cadence 下轮。
1. [x] 5.2 单测：`hourly` flow、reconciler 停 3h 后恢复 → `missed >= 2`，读面读到「错过 2 轮」。
1. [x] 5.3 单测：连续失败 3 次 → `consecutive_failures=3`、读面 `failing`。
1. [x] 5.4 回归：`paused` 不动；成功路径 cadence 推进不变；migration 旧行 null 不报错。
1. [x] 5.5 负例：失败不推进 `last_run_at`（不会「一次失败丢整周期」），但也不每 tick 热跑（退避生效）。
## Evidence
- Implementation: commit db56f2d (pushed to origin/main)
- Tests: 29 dataflow tests pass in worktree
- Migration: 0037_dataflow_steward_v2
