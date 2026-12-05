# Proposal

## Why

`redeem_pairing_token` read the token row, checked `used_at`, then wrote
`used_at` in a later transaction. Two concurrent requests could both pass the
check and each mint a long-lived connector key from one one-time token.

## What Changes

- The claim is a single conditional `UPDATE ... WHERE id = ? AND used_at IS NULL`;
  only a row count of 1 may mint a key.
- A losing racer rolls back and raises `EdgeAuthError("pairing token already used")`.
- Key creation and the claim commit in the same transaction.

## Capabilities

### New Capabilities

- `edge-pairing-token-atomicity`: a one-time pairing token is redeemed at most
  once under concurrency.

### Modified Capabilities

（无）

## Impact

- 代码：`fd_open_data_mcp/edge/pairing.py`。
- 数据：无 schema 变化；`used_at` 唯一性由条件更新保证。
