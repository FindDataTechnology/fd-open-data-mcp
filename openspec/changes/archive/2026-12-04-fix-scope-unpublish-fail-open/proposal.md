# Proposal

## Why

`scoping.set_indicators_verified` caught `OperationalError`/`ProgrammingError`
and returned `{"updated": 0, "unknown": [...]}`. The REST unpublish endpoint
therefore answered HTTP 200 for a database failure, and the body read as "these
codes do not exist" — while in truth nothing was withdrawn and the indicators
stayed public.

## What Changes

- Storage failures raise `ScopeStorageError` instead of returning a result.
- The REST face maps it to HTTP 503 `{"error": "storage_unavailable"}`; the
  response never contains `updated`/`unknown`, so it cannot be mistaken for a
  completed or code-absent withdrawal.

## Capabilities

### Modified Capabilities

- `scope-rest-api`: the publish/unpublish requirement gains the storage-failure
  contract.

## Impact

- 代码：`fd_open_data_mcp/scoping.py`、`fd_open_data_mcp/scope_rest.py`。
- 行为：dev sqlite 未建 `registry_entries` 时不再假装 200，改为 503。
