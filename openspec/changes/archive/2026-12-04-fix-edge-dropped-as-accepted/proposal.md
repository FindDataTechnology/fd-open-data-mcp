# Proposal

## Why

`POST /edge/observations` reported `accepted: true`, HTTP 200 and provider
state `ok` even when `write_cache` dropped every row (retention window, contract
gate, …). A runner that trusts `accepted` never retries rows the hub refused to
store, so data is lost silently while both sides report success.

## What Changes

- `accepted` now means "every row was stored": it is false whenever
  `dropped > 0`.
- A batch with drops answers HTTP 207 with `error: "partial_write"` (some
  stored) or `"write_rejected"` (none stored), plus written/dropped counts.
- Provider state records `write_failed` (with the dropped count) instead of
  `ok`, so the dispatch side does not treat the provider as healthy.

## Capabilities

### New Capabilities

- `edge-delivery-acknowledgement`: the delivery response and provider state
  reflect what was actually persisted.

### Modified Capabilities

（无）

## Impact

- 代码：`fd_open_data_mcp/edge/rest.py`；`EdgeProviderState.last_outcome` 取值
  增加 `write_failed`。
- 下游：`fetch/dispatch.py` 对非 ok/no_data 的 outcome 已按不可用处理，无需改。
