# Proposal

## Why

盯梢闭环的「调度」这一腿有静默失败：**一次失败的回合仍然吃掉整个 cadence 周期**，且漏跑的周期不留痕。

源码取证（`fd-open_data_mcp/dataflow.py` / `dataflow_reconcile.py`）：

1. **`last_run_at` 在执行前无条件前推**：`run_data_flow_round` 第 168 行 `flow.last_run_at = now` 在**任何 refresh/notify 之前**执行。随后若 refresh 失败（:186-189 `last_outcome="refresh_failed"`）或送达/看板失败，`last_run_at` 已经前进。
2. **`is_due` 用 `now - last_run_at >= interval`**（`dataflow_reconcile.py:49-58`）——于是失败回合把 `last_run_at` 推前后，该 flow **要再等一整个周期**才「到期」重试。后果：
   - `daily` flow 在 09:00 那轮源超时失败 → 直到**次日 09:00** 才再跑，中间 24h 无数据、无重试。
   - `hourly` 失败 → 再等 1h。
   一次偶发失败 = 整个周期静默丢失（而 `refresh_failed` 明明已知）。
3. **漏跑不留痕**：reconciler 停机/发布窗口错过若干周期后（pod 不在，无 tick），恢复时只跑**一次**；错过的几轮无从记录（`DataFlow` 无 `missed`/`catchUp` 字段；对比 paas cron 有 `missed`/`catchUpPending`/`lastMissedAt`）。`is_due` 固定间隔还会让「每天 09:00」随 tick 延迟逐日漂后（无锚定时刻）。
4. 无 `next_due_at` 概念，读面只能看 `last_run_at`，owner 看不到「本该 09:00 跑、实际 09:40」。

后果：owner 设「每天 09:00 盯 CPI」，某天 09:00 那轮源抖动失败 → 当天**不会**有任何数据/推送，且没有任何地方说「今天这轮失败了、下次重试何时」，直到明天。这与本会话在 `fd-open-data-mcp` 发现的「零送达记 ok」「看板 kept 伪装新鲜」同族——闭环每一腿都在「失败/空闲被记成正常」。

## What Changes

让 cadence 的「失败 / 漏跑」可重试且留痕：

1. **成功才推进调度位**：区分 `last_attempt_at`（每次尝试就记）与 `last_run_at`（**成功**才推进）。`is_due` 基于 `last_run_at`（成功），使失败回合在**下一个 tick** 即可重试（受限于最小重试间隔，避免热循环）。
2. **失败退避 + 上限**：失败后按退避重试（如 5/15/60min，封顶到下一个 cadence 点），连续失败 N 次记 `failing`，读面显「连续失败 K 次、上次原因」。
3. **漏跑留痕**：`is_due` 计算时若 `now - last_run_at > 2×interval`（错过至少一轮），记 `missed += floor((now-last_run_at)/interval) - 1`（或 `last_missed_at`）并在读面/通知显式报「错过 N 轮」；恢复后按策略补跑最近一轮（不无限补跑积压）。
4. **（可选）锚定时刻**：`daily`/`weekly` 记录目标时刻（如 `09:00`），`is_due` 用「过了今天的锚点且今日未跑」而非「距上次满 24h」，消除逐日漂移。若本 change 过大，锚定单列。

## Impact

- 能力：`data-flow-steward`（盯梢调度）、`DataFlow` 模型、reconcile tick。
- 文件：`fd_open_data_mcp/dataflow.py`（`last_run_at` 改为成功才推进；新增 `last_attempt_at`）、`dataflow_reconcile.py`（`is_due`/退避/漏跑计数）、`models.py`（新增 `last_attempt_at`/`missed`/`last_missed_at` 列 + migration）、读面 `toDict`。
- 真源：新增列（向后兼容，旧行 null）；不改 refresh/notify 语义。migration 幂等。
- 风险：中——调度语义改动 + migration。要回归：成功回合仍按 cadence 推进；失败回合同 cadence 内可重试（不退化成每 tick 热跑）；漏跑计数正确；连续失败可读；`paused` flow 不动。
- 负例自证：`daily` flow 09:00 轮 `refresh_failed` → `last_run_at` **不动**、`last_attempt_at` 前进；下一 tick（15min 后）`is_due` 为真（在退避窗口后）可重试；连续失败 3 次后读面显 `failing` + 原因。reconciler 停 3h 后（`hourly` flow）恢复 → `missed≥2` 且读到「错过 2 轮」。
