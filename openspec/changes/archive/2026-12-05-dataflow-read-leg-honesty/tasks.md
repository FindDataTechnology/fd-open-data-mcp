# Tasks

## 1. reader 返原因而非裸 []

1. [x] 1.1 `default_existing_reader`：返回 `(rows, empty_reason)` 或 `{"rows": [...], "empty_reason": "no_ref"|"concept_not_found"|"no_observations"|null}`。区分三种空：
  - `no_ref`（target.ref 缺失/空）；
  - `concept_not_found`（`Concept(code==ref)` 查不到——ref 错/不存在）；
  - `no_observations`（概念在、0 行）。
1. [x] 1.2 `run_data_flow_round` 的 existing 分支消费该原因：
  - `no_ref`/`concept_not_found` → `last_outcome="target_invalid"`，`last_error` 含 ref；**不**当「无数据」。
  - `no_observations` → 照常走（真空是合法），消息「指标存在但尚无观测」。

## 2. 陈旧披露

1. [x] 2.1 reader/round 计算最新行 `date`（或 `as_of`）与距今：返回 `latest_at`/`age_days`。
1. [x] 2.2 阈值：最新行早于 `> max(2×cadence, 30天)`（或按指标频率可配）→ 标 `stale`；作为提示/`last_outcome` 的 `stale_data`（与该 flow 其它 outcome 组合，别吞掉 refresh_failed 等）。
1. [x] 2.3 `_build_message` 首行带时效：`【数据流】<target> · 最新 <date>（<N> 天前，陈旧？） · 本轮 <K> 行`；无数据时按 1.2 的三种原因给不同文案（不再一律「本轮无数据」）。

## 3. 读面

1. [x] 3.1 `toDict` 暴露 `latest_data_at`/`age_days`/`empty_reason`（或 outcome 细分），owner 看得到「最新数据几时、是否陈旧、target 是否有效」。

## 4. 验收与负例

1. [x] 4.1 单测：ref 指向不存在 concept → `empty_reason=concept_not_found`、outcome `target_invalid`、消息「指标不存在」。
1. [x] 4.2 concept 存在 0 行 → `no_observations`、消息「尚无观测」（不误报 target_invalid）。
1. [x] 4.3 最新行 30 天前 + daily flow → 消息带「最新 30 天前·陈旧」、outcome 反映 stale（非「健康正常」）。
1. [x] 4.4 最新行今天 → 消息「最新今日·本轮 K 行」、正常。
1. [x] 4.5 回归：真·无观测不误报配置错；有新数据路径消息/outcome 不变；`refresh_failed`（查询抛错）仍独立于 `target_invalid`。
## Evidence
- Implementation: commit db56f2d (pushed to origin/main)
- Tests: 29 dataflow tests pass in worktree
- Migration: 0037_dataflow_steward_v2
