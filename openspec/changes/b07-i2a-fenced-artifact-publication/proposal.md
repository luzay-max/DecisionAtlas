## Why

B07-I1b serializes lease metadata but cannot protect Artifact writes or their checkpoints. The importer currently owns an internal commit, so moving it into a worker would permit stale execution and partial lifecycle publication.

## What Changes

- Separate GitHub source preparation from legacy publication without changing the existing import entry point or its progress callbacks.
- Add an unused PostgreSQL-only, whole-source-batch publisher that validates ownership after locking and commits Artifacts, operation identity and checkpoint together.
- Reject ambiguous historical Artifact identities, conflicting requests and unsupported stage transitions; resolve uncertain commits through explicit readback rather than automatic replay.
- Add deterministic PostgreSQL concurrency/rollback tests to the existing CI lane.

## Capabilities

### New Capabilities
- `import-artifact-publication`: Fenced first-source-batch publication and immutable receipt readback for b07-v1 jobs.

### Modified Capabilities

None. Lease primitives remain separate and the legacy runtime contract is preserved.

## Impact

Engine ingest preparation, a new publication repository, isolated tests, PostgreSQL CI and development evidence. Existing lifecycle checkpoint columns suffice. No worker activation, API producer switch, schema migration, automatic recovery, pause/resume enablement, model calls or deployment.
