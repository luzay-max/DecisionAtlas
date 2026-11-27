## Why

D1b persists legacy-history quarantine and webhook delivery identities, but runtime enqueue currently bypasses them. Webhook active-job inspection and enqueue also occur in separate transactions.

## What Changes

- Enforce owner/repository quarantine on manual and webhook enqueue and before legacy background execution starts.
- Serialize admission and active-workspace checks in one transaction; keep provider preflight outside the admission lock.
- Persist webhook disposition, immutable response snapshot, and any job together; redelivery returns the recorded result without rescheduling.
- **BREAKING**: reject missing/invalid delivery IDs and ambiguous repository inputs; reject reuse of a delivery identity with another payload/event.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `import-history-quarantine`: Runtime transactional admission and legacy-start enforcement.
- `github-app-webhook-incremental-sync`: Durable replay of webhook outcomes and atomic delivery/job publication.

## Impact

Engine import jobs, import routes, admission repository, repository normalization, migration 0015 (delivery response snapshot), Engine tests, PostgreSQL CI, and OpenSpec. No new dependencies. Worker execution, leases, recovery, pause/resume, operational cutover, production migration, deployment, and remote writes remain outside this slice.
