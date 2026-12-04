# Proposal

## Why

旗舰场景「盯一个数据，每天推我企微／发我一张看板」由 `run_data_flow_round`（`fd_open_data_mcp/dataflow.py:151`）执行：每轮 refresh→notify→dashboard，并把 `flow.last_outcome` 写回。但它的成败判定有一个**静默成功**缺口：

```python
if delivery.get("failed", 0) and not delivery.get("sent", 0):
    flow.last_outcome = "delivery_failed"
elif dash["status"] == "failed":
    flow.last_outcome = "partial"
else:
    flow.last_outcome = "ok"
```

当本轮**一条都没发、也没有失败**——即 `{sent: 0, failed: 0, skipped: ≥1}`——第一个分支（要 `failed>0`）不成立、dashboard 若无则 skipped → 落进 `else: last_outcome = "ok"`。**「什么都没送达」被记成「ok」。**

这个 `sent:0/failed:0/skipped:N` 是**真实常态**，不是边角：
- `notify()` 对「owner 没绑任何通道」返回 `skipped:not_bound`（`notify.py`；`test_channel_bindings.py:42,74` 断言的就是这个）；
- 通道声明了但 `no_url`/`bot_unconfigured`/`email_unavailable` 也各自 `skipped`（`notify.py:59,76,97`）——全 skipped 时同样 `sent=0,failed=0`。

后果：owner 建了「盯 CPI_YOY 每天推我企微」，但**企微没绑/绑定失效** → 每轮 cron 都 `ok`，账本/探针/看板全绿，实际一条都没推出去。owner 以为在跑，其实静默空转——正是本产品反复要治的「报成功但没送达」（constraint `closed-loop-must-have-probe-and-reader` 的「假绿」形态）。且在途的 `data-flow-steward` 那一族正是靠 `last_outcome` 判健康/触发补救——`ok` 会骗过它。

真机/测试取证：`run_data_flow_round` 分支如上；`tests/test_dataflow*.py` **没有任何用例覆盖「全 skipped → last_outcome」**（`grep not_bound` 只命中 notify 层测试，不命中 round 层），即该行为**既错又无人守**。

## What Changes

把「一条都没送达」明确记为**非 ok**，并区分原因：

1. **判定补分支**：`run_data_flow_round` 在 `sent==0 and failed==0` 时，不再落 `ok`：
   - 若存在 `skipped`（含 `not_bound`/`no_url`/`bot_unconfigured`/`email_unavailable`）→ `last_outcome = "nothing_delivered"`（或 `undelivered`），`last_error` 记第一条 skipped 的 reason（如 `not_bound`）。
   - 真正空且无通道配置（`delivery_targets` 为空且 owner 未绑）→ 同上 `nothing_delivered`，原因是 `no_bound_channel`。
2. **`sent==0 且 failed>0`** 仍 `delivery_failed`（既有）；`sent>0` 才可能 `ok`/`partial`。
3. **读面诚实**：`data_flow_list`/`toDict`/看板把这一个 outcome 明确呈现为「未送达（原因）」而非「运行正常」；owner 一眼看到「你的企微没绑，一条都没推出去」。
4. **补救指引**：该 outcome 下给出「去绑通道」的下一步（复用 channel binding 入口）。

## 同一静默家族的第二半：看板「委派了但没验证」

`run_data_flow_round` 还有一处同性质的静默成功，本 change 一并收口：

- `reconcile_once`（`dataflow_reconcile.py`）对「壹座可接管」的 flow（`has_yizuo_dashboard_capability` 真）把 `dashboard_update` 传 `None`，把看板刷新**委派给壹座 chart-refresh**——但 `has_yizuo_dashboard_capability` 只是**静态分类** `flow.source_kind ∈ YIZUO_DASHBOARD_SOURCE_KINDS`（「existing 源用 read_series 可绑」），**不验证**壹座真刷新了。
- 于是 `run_data_flow_round` 里 `dashboard_update is None` → `dash = {"status":"skipped","reason":"no_dashboard_updater"}`，**即便 `flow.dashboard_ref` 已设也不判失败**：round 照记 `ok`，而看板可能从未渲染/已陈旧。
- 全仓 `grep` 无任何**看板新鲜度探针**（`dashboard_ref` 只被存/展示，无 `last_refresh`/stale 检查）。

→ 同一个「`last_outcome="ok"` 但闭环的另一半（送达 / 看板）其实没发生」。本 change 的修法顺带覆盖：**当 `flow.dashboard_ref` 存在**时，
- 或有更新器（fallback）真更新 → 记 `dash.status=updated`；
- 或委派给壹座 → 不能假 `ok`：读面须能确认该看板**最近一次真被刷新**（时间戳/版本），否则记 `dashboard_unverified`（或把看板新鲜度并入判据），不默认 `ok`。

## Impact

- 能力：`data-flow-steward`（盯梢闭环）、`alert-delivery` 的成败记账、`data_flow` 读面。
- 文件：`fd_open_data_mcp/dataflow.py`（outcome 判定）、`models.py`/`toDict`（outcome 枚举 + 读面）、可能的看板/通知；`tests/test_dataflow*.py`（补全 skipped 用例）。
- 真源：不改 notify 的逐条结局（已正确）；只改「聚合成败」与「读面呈现」。
- 风险：低—中——改 `last_outcome` 语义会波及任何按 `ok` 判健康的消费者（reconcile、探针、看板）。要回归：真送达仍 `ok`；有一失败无成功仍 `delivery_failed`；全 skipped → `nothing_delivered` 且读面显原因；`no_reader`/`refresh_failed` 路径不变。
- 负例自证：构造 owner 未绑通道的 flow 跑一轮 → `sent=0,failed=0,skipped≥1` → 断言 `last_outcome=="nothing_delivered"`、`last_error` 含 `not_bound`、读面不显示「ok」；再绑一个通道重跑 → `sent≥1` → `ok`。
