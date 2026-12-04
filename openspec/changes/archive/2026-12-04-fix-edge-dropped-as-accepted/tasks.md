# Tasks

- [x] 1.1 Set `accepted = (dropped == 0)` and expose counts.
- [x] 1.2 Return HTTP 207 with `partial_write` / `write_rejected` when rows were dropped.
- [x] 1.3 Record provider state `write_failed` with the dropped count.
- [x] 1.4 Add red/green tests for all-dropped and partial batches.
- [x] 1.5 Review follow-up: the runner now inspects the 207 body and raises `EdgeDeliveryRejected` instead of counting a refused batch as delivered (tests: rejected/partial/no_data).
