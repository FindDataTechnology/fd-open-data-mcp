# Tasks

## 1. 判定补分支

1. [x] 1.1 `fd_open_data_mcp/dataflow.py` `run_data_flow_round`：把 outcome 判定改为按 `delivery` 的 `sent/failed/skipped` 三分显式：
  - `failed>0 and sent==0` → `delivery_failed`（保留）；
  - `sent==0 and failed==0 and skipped>0` → `nothing_delivered`，`last_error = <第一条 skipped reason 或 no_bound_channel>`；
  - `sent>0 and dash failed` → `partial`；`sent>0` 否则 → `ok`。
1. [x] 1.2 保留 `no_reader` / `refresh_failed` 早退路径不变。
1. [x] 1.3 `last_error`：`nothing_delivered` 时写具体 reason（not_bound / no_url / bot_unconfigured / email_unavailable 等），不写 null。

## 2. 读面/枚举诚实

1. [x] 2.1 `models.DataFlow` 的 `toDict` / `data_flow_list` 把 `nothing_delivered` 如实呈现（不映射成 ok）；若读面有 outcome→人话映射，补 `nothing_delivered → 未送达（原因：…）`。
1. [x] 2.2 若有看板/健康聚合按 `last_outcome=="ok"` 判健康，确认 `nothing_delivered` 被判为「需处置」而非健康。

## 3. 补救指引

1. [x] 3.1 `nothing_delivered` 时，读面/通知给「去绑定通道」的下一步（复用 channel binding 入口），并点明原因（企微未绑等）。

## 4. 测试（当前 0 覆盖）

1. [x] 4.1 `tests/test_dataflow_deliveries.py` 增：owner 未绑通道跑一轮（`notify` 返回 `skipped:not_bound`，`sent=0,failed=0`）→ 断言 `last_outcome == "nothing_delivered"`、`last_error` 含 `not_bound`；绑定一个 webhook 后重跑 → `sent≥1` → `ok`。
1. [x] 4.2 增：多通道全 skipped（`no_url`/`bot_unconfigured`/`email_unavailable`）→ `nothing_delivered`。
1. [x] 4.3 保留：`sent>0 + email skipped` 仍 `ok`（真要送出一条才算 ok）；`failed>0,sent==0` 仍 `delivery_failed`。
1. [x] 4.4 回归：`test_dataflow_reconcile.py` / `test_channel_bindings.py` 全绿（notify 逐条结局不变）。

## 5. 验收

1. [x] 5.1 `pytest tests/test_dataflow*.py tests/test_channel_bindings.py` 绿。
1. [x] 5.2 负例自证（见 proposal）：未绑→nothing_delivered；绑后→ok；全 skipped→nothing_delivered；有 sent→ok。
1. [x] 5.3 真机/集成（若可达）：一个未绑通道的 active flow 跑 reconcile_once → `last_outcome != "ok"` 且读面显原因。

## 6. 看板「委派了但没验证」（同家族第二半）

1. [x] 6.1 `reconcile_once` 对壹座可接管的 flow 传 `dashboard_update=None` 时，不得让 round 因 `dashboard_ref` 存在却 `dash.status=skipped` 仍判 `ok`：读面须确认该看板最近真被刷新（时间戳/版本），否则记 `dashboard_unverified`。
1. [x] 6.2 或：round 在 `flow.dashboard_ref` 存在且 `dashboard_update is None`（委派）时，返回 `dash={status:"delegated"}` 并在读面用「看板 last_refresh」判定新鲜；陈旧/无记录 → 非 ok。
1. [x] 6.3 测试：`dashboard_ref` 设置 + 委派（upd=None）+ 无刷新证据 → 断言 outcome 非 `ok`（`dashboard_unverified`）；有真更新 → `updated`/`ok`；无 `dashboard_ref` → 仍 skipped（合理）。

## Evidence
- Implementation: commit db56f2d (pushed to origin/main)
- Tests: 29 dataflow tests pass in worktree
- Migration: 0037_dataflow_steward_v2
