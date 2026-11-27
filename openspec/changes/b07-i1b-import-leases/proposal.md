## Why

B07-I1a protects import admission, but execution still depends on API-process BackgroundTasks. Before connecting an independent executor, ADR-0005 requires separately testable atomic ownership and expired-owner rejection.

## What Changes

- Add PostgreSQL 17-only first-claim, heartbeat and expired-lease invalidation primitives with owned, bounded transactions.
- Require explicit b07-v1 protocol and pristine never-started state; preserve quarantine and workspace exclusivity at claim.
- Invalidate expired ownership into manual_intervention without replaying effects or erasing checkpoints/pause intent.
- Add local contract tests and isolated PostgreSQL concurrency tests to the existing CI lane.

## Capabilities

### New Capabilities
- `import-job-leases`: Bounded PostgreSQL first-claim and lease lifecycle primitives, with no runtime worker connection.

### Modified Capabilities

None.

## Impact

Engine repositories, legacy start protocol guard, synthetic tests, PostgreSQL CI, and development evidence. Existing lifecycle columns suffice: no migration, dependency, API producer switch, worker process, deployment or pause/resume enablement.
