## 1. Change contract

- [x] 1.1 Record the proposal, design boundaries, and migration/rollback limitations.
- [x] 1.2 Specify the quarantine and webhook-delivery schema contracts.
- [x] 1.3 Sync the new capability and webhook delta into the main OpenSpec specs.

## 2. Schema and migration

- [x] 2.1 Add strict canonical GitHub repository identity normalization.
- [x] 2.2 Add conservative legacy-history quarantine backfill and fail-closed migration preflight.
- [x] 2.3 Add auditable quarantine clearance constraints and active-scope uniqueness.
- [x] 2.4 Add the installation-scoped webhook delivery ledger with payload digest and delivery uniqueness.

## 3. Verification

- [x] 3.1 Add SQLite migration, backfill, constraints, rollback, and malformed-identity tests.
- [x] 3.2 Add PostgreSQL 17 migration and constraint coverage.
- [x] 3.3 Run focused Engine tests and fix failures.
- [x] 3.4 Run `openspec validate --all --strict` and governance protocol preflight/postflight.
- [x] 3.5 Record validation limits and handoff status; leave runtime worker/cutover gates for separate changes.
