## Why

Before a future durable import worker can replay jobs, existing import history must be treated conservatively: legacy jobs do not prove which source revision or extraction operation produced their effects. GitHub webhook receipts also need a durable identity and deduplication key before the worker cutover can rely on them.

## What Changes

- Add a schema foundation for owner-scope or repository-scoped legacy-history quarantine, with auditable operator clearance.
- Backfill legacy jobs using one canonical GitHub repository identity only when the stored identity evidence agrees; quarantine the full owner scope when it is missing, malformed, or conflicting.
- Fail the migration before schema writes when legacy workspace ownership or GitHub installation identity is unsafe or ambiguous.
- Add a webhook delivery ledger keyed by GitHub installation and delivery ID, storing a payload digest and disposition metadata without storing the raw payload.
- Preserve legacy jobs and reviewed decision/source-reference rows; do not invent historical operation fingerprints.
- Validate the migration and constraints on SQLite and PostgreSQL 17.

## Capabilities

### New Capabilities

- `import-history-quarantine`: Conservative migration of unverifiable legacy import history into explicit repository- or owner-scope quarantine records.

### Modified Capabilities

- `github-app-webhook-incremental-sync`: Add the persistent schema contract for unique webhook delivery identities and payload-digest storage.

## Impact

- Adds Alembic migration `0014_b07_d1b_quarantine` and a strict GitHub repository canonicalizer.
- Adds ORM models and SQLite/PostgreSQL 17 migration and constraint tests.
- Adds no enqueue/claim enforcement, worker process, retry behavior, API/UI surface, feature-flag change, or production cutover. Those remain separate B07 implementation and authorization steps.
