# edge-pairing-token-atomicity Specification

## Purpose
TBD - created by archiving change fix-pairing-token-atomic. Update Purpose after archive.

## Requirements

### Requirement: Pairing token redemption is atomic

Redeeming a pairing token SHALL claim it with a single conditional database
operation that succeeds only while `used_at IS NULL`. Concurrent redemptions of
the same token SHALL result in exactly one connector key; every losing request
SHALL fail with `EdgeAuthError("pairing token already used")` and SHALL mint no
key. The key row and the used-mark SHALL be committed in the same transaction.

#### Scenario: Two stale readers race

- **WHEN** two sessions both observed the token as unused and then redeem it
- **THEN** exactly one connector key is created
- **AND** the second redemption raises "pairing token already used"

#### Scenario: Replay after redemption

- **WHEN** a token is redeemed a second time after the first commit
- **THEN** it is rejected and the first key remains valid
