## 1. Contract

- [x] 1.1 Record the approved admission slice, OpenSpec requirements and runtime boundaries.

## 2. Implementation

- [x] 2.1 Add shared transaction serialization and canonical quarantine lookup.
- [x] 2.2 Add atomic manual enqueue and pre-start quarantine checks with provider preflight outside admission locks.
- [x] 2.3 Persist webhook response snapshots with migration 0015 and implement atomic delivery/job publication and replay.
- [x] 2.4 Return explicit API errors for quarantine and invalid/conflicting deliveries.

## 3. Verification and handoff

- [x] 3.1 Test quarantine scope/spelling/source boundaries, legacy-start rejection and SQLite concurrent admission.
- [x] 3.2 Test webhook replay, digest/event conflict, invalid headers, signature verification, atomic rollback and migration compatibility.
- [x] 3.3 Add isolated PostgreSQL 17 transaction/concurrency coverage to the existing CI lane.
- [x] 3.4 Run focused and broader Engine tests, strict OpenSpec validation and governance checks; record results and limits.
