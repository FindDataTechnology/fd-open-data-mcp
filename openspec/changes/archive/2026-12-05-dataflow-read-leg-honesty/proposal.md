# Proposal

## Why

盯梢闭环的「取数」这一腿把三种完全不同的现实压成同一个 `[]`，并且不披露数据陈旧：

源码取证（`fd_open_data_mcp/dataflow_reconcile.py` / `dataflow.py`）：

1. **`[]` 混同四种情况**：`default_existing_reader`（:57-80）在下列任一情况都 `return []`：
   - flow 的 `target.ref` **缺失/为空**；
   - `Concept(code == ref)` **查不到**（ref 拼错/概念不存在）；
   - 概念存在但**无 observations**（该指标尚无数据）；
   - 查询抛错（上层 `run_data_flow_round` 会另 catch 成 `refresh_failed`，但 reader 自身对「ref 空/概念无」静默 `[]`）。
   于是 `_build_message`（dataflow.py）对空统一输出「**本轮无数据**」——owner 无法区分「指标正常但今天没新数」与「你把 ref 写成 `CPI_YOY` 但库里是 `CPI_YOY_MOM`，永远取不到」。一个**拼错的 target ref** 会静默「无数据」到永远，无任何信号。
2. **不披露陈旧**：`_build_message` 展示 `rows[:5]` 与「本轮 N 行」，但**不显示最新一行的日期/距今多久**。若某指标最新数据停在 30 天前，「每天盯它」的 flow 每天推「本轮 5 行」——owner 以为在跟踪最新值，其实一直在发一个月前的旧数（semantic_observations 的 `as_of`/`date` 明明有）。

后果：与本会话在其它腿发现的问题同族——取数腿把「配置错 / 无数据 / 数据陈旧」都渲染成「正常（无数据或 N 行）」。owner 的「盯 CPI 每天推我」可能：ref 拼错→永远「无数据」；或数据源停更→永远推旧值，都不报警。

## What Changes

让取数腿区分「配置问题 / 真空 / 陈旧」并如实披露：

1. **区分 `[]` 的原因**：`default_existing_reader` 返回带原因的结果（如 `(rows, reason)` 或 `{"rows", "empty_reason"}`），`empty_reason ∈ {no_ref, concept_not_found, no_observations}`。
   - `no_ref` / `concept_not_found` → **配置问题**（非「无数据」）：`last_outcome="target_invalid"`、消息「目标指标 `X` 在库里不存在，请检查 ref」、读面标红。
   - `no_observations` → 真空：消息「指标存在但尚无观测」（如实，可正常）。
2. **披露最新数据时刻/陈旧度**：消息与读面显示「最新数据：`<date>`（距今 N 天）」；若最新行早于合理阈值（按 cadence，如 > 2×cadence 或 > 30 天），标注「数据陈旧」并计入 outcome（`stale_data` 或作为提示，不静默当新鲜）。
3. **消息首行给时效**，不只在明细里堆日期：`【数据流】CPI_YOY · 最新 2026-11-05（29 天前，陈旧）· 本轮 5 行`。

## Impact

- 能力：`data-flow-steward`（取数腿的诚实）、`DataFlow` 的 outcome/读面。
- 文件：`fd_open_data_mcp/dataflow_reconcile.py`（reader 返原因 + 陈旧判定）、`dataflow.py`（`_build_message` 时效/陈旧、outcome 分支 `target_invalid`/`stale_data`）、读面 `toDict`。
- 真源：不改 observations 存储；只改读取结果的语义化与消息呈现。语义：`target_invalid` 是需要 owner 处置的配置错（非「无数据」）。
- 风险：低—中——纯读面/消息语义。要回归：真·无观测仍「无数据」不误报配置错；ref 错 → `target_invalid` 标红；有新数据 → 正常 + 时效；数据陈旧 → 标陈旧。
- 负例自证：ref 指向不存在的 concept → `target_invalid`、消息「指标不存在」；concept 存在但 0 行 → 「尚无观测」；最新行 30 天前 → 消息带「最新 30 天前·陈旧」且 outcome 非「健康正常」；最新行今天 → 「最新今日·本轮 N 行」无妨。
