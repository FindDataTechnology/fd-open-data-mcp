# Proposal

## Why

`POST /edge/observations` authenticated a connector key and then trusted the
request body's `provider`. A key paired for provider A could therefore write
observations attributed to provider B — the same `write_cache` path, but under
another provider's identity. Pairing tokens and connector keys carried no
provider at all.

## What Changes

- `EdgePairingToken` and `EdgeConnectorKey` gain `provider_name`; a token is
  issued for exactly one provider and the key inherits that binding.
- The write path verifies `key.provider_name == body.provider`; a mismatch is
  `403 provider_mismatch`, and an unbound (legacy/NULL) key fails closed with
  `403 key_not_bound`.
- Migration `0036_edge_key_provider_binding` adds the nullable columns for
  existing installs (existing rows must be re-paired).

## Capabilities

### New Capabilities

- `edge-key-provider-binding`: an edge credential authorizes exactly the
  provider it was paired for.

### Modified Capabilities

（无）

## Impact

- 代码：`models.py`、`edge/pairing.py`、`edge/rest.py`、`probe/edge_chain.py`。
- 数据：`edge_pairing_tokens` / `edge_connector_keys` 各加一列（nullable）；
  历史行在写路径 fail closed，需重新配对。
- 契约：`issue_pairing_token` 现在必须给 provider；README 补一句。
