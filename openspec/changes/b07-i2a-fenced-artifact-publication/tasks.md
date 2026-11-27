## 1. Preparation boundary

- [x] 1.1 Add immutable batch snapshots and read-only source preparation; preserve legacy importer callbacks and results with regression tests.

## 2. Protected publication

- [x] 2.1 Implement bounded lock-first PostgreSQL publication, identity/quarantine checks and atomic first-stage checkpoint.
- [x] 2.2 Implement exact-repeat receipts, conflict rejection and explicit uncertain-commit readback without replay.

## 3. Verification and handoff

- [x] 3.1 Add isolated PostgreSQL race, expiry, rollback, timeout and commit-acknowledgement tests to existing CI.
- [x] 3.2 Run focused/full Engine regression and OpenSpec validation; review diff, synchronize main spec and record actual evidence and runtime boundaries.
