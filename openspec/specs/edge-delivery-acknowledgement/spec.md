# edge-delivery-acknowledgement Specification

## Purpose
TBD - created by archiving change fix-edge-dropped-as-accepted. Update Purpose after archive.

## Requirements

### Requirement: Delivery acknowledgment reflects persisted rows

The edge observation endpoint SHALL NOT report a batch as fully accepted when
any row was dropped by the write path. `accepted` SHALL be true only when
`dropped == 0`. When `dropped > 0` the response SHALL be HTTP 207, carry
`written` and `dropped`, and set `error` to `partial_write` when at least one
row was stored or `write_rejected` when none was. The provider state SHALL be
recorded as `write_failed` with the dropped count, never `ok`.

#### Scenario: Every row dropped

- **WHEN** `write_cache` returns `None` for all submitted observations
- **THEN** the response is 207 with `accepted: false`, `written: 0`,
  `dropped: n`, `error: "write_rejected"`
- **AND** provider state is `write_failed`

#### Scenario: Partial write

- **WHEN** one of two observations is stored and one is dropped
- **THEN** the response is 207 with `accepted: false`, `written: 1`,
  `dropped: 1`, `error: "partial_write"`

#### Scenario: Clean batch

- **WHEN** every observation is stored
- **THEN** the response is 200 with `accepted: true`, `dropped: 0`

### Requirement: Runner treats a refused batch as undelivered

The edge runner SHALL NOT report a run as delivered when the hub answered the
observation POST with `accepted: false` and an `error` (`partial_write` /
`write_rejected`). HTTP 207 parses as success in `urllib`, so the runner SHALL
inspect the body and raise `EdgeDeliveryRejected` carrying the payload. A
`no_data` delivery (empty batch, `accepted: false` without `error`) is not a
rejection and SHALL NOT raise.

#### Scenario: 207 with write_rejected raises

- **WHEN** the hub returns `{"accepted": false, "error": "write_rejected", ...}`
- **THEN** `run_and_post` raises `EdgeDeliveryRejected` and does not report success

#### Scenario: no_data is not a failure

- **WHEN** the runner posts an empty batch and the hub returns `accepted: false`
  with no `error`
- **THEN** `run_and_post` returns normally

