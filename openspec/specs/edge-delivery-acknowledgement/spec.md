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
