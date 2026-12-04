# Tasks

- [x] 1.1 Add `provider_name` to `EdgePairingToken` and `EdgeConnectorKey`.
- [x] 1.2 Require `provider` in `issue_pairing_token` and carry it into the key on redeem.
- [x] 1.3 Reject cross-provider writes with 403 `provider_mismatch`; fail closed on unbound keys.
- [x] 1.4 Add migration `0036_edge_key_provider_binding`.
- [x] 1.5 Update probe/test callers and add red/green tests (cross-provider, legacy unbound).
