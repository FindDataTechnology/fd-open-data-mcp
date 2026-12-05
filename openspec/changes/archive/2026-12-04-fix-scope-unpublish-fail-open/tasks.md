# Tasks

- [x] 1.1 Raise `ScopeStorageError` from `set_indicators_verified` on DB errors.
- [x] 1.2 Map it to HTTP 503 `storage_unavailable` in the REST face.
- [x] 1.3 Ensure the error body omits `updated`/`unknown`.
- [x] 1.4 Replace the old honesty test with red/green failure tests.
