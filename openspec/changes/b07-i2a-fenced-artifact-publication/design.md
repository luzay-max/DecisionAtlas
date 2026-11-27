## Context

The approved I2a slice follows ADR-0005 sections 14 and 19. I1b provides PostgreSQL lease transactions, but GitHubImporter.import_repo commits internally. Artifact has no database unique key and historical source IDs can be null or duplicated.

## Goals / Non-Goals

Goals: a usable preparation/publication boundary, lock-first domain protection, first-batch atomic checkpoint, safe duplicate requests and uncertain-commit readback.

Non-goals: runtime worker connection, new-protocol producers, arbitrary callbacks, index/extraction publication, stage retries, pause acknowledgement, SQLite ownership, production cutover or schema changes.

## Decisions

- Preserve import_repo and its legacy commit/progress behavior. Extract prepare_repo returning immutable, JSON-snapshotted source rows and summary; it performs no Artifact writes. Network fetching finishes before publication begins. Frozen preparation is retained for retries; fetching again creates a new capture identity.
- Add a separate publisher using the existing bounded fresh-session lease transaction protocol. Lock owner admission, workspace, then job; sample a separate clock_timestamp after the job lock. Revalidate owner/repo, quarantine and workspace exclusivity. Require b07-v1, matching worker/token/generation, running state, no pause intent and live lease before any domain SQL mutation. Never pass the Session to a caller callback.
- Support only the first complete source publication. An explicit job-scoped operation key plus a canonical fingerprint of the complete prepared rows/summary/window identifies it. Existing checkpoint_json/checkpoint_version store the committed receipt and row IDs. Later stages must preserve this identity when designed; this slice refuses unrelated/noninitial checkpoints.
- Upsert all rows and checkpoint in one transaction. Preflight rejects null/blank or duplicated historical source identities, duplicates in the incoming batch and repository mismatches. Do not retrofit a global unique constraint or alter historical rows. Cooperative owner/workspace/job serialization protects this unused entry point; mixed legacy writers still require the future exclusive cutover.
- A repeated exact request under live ownership returns the recorded receipt without writes; a mismatching operation key or fingerprint fails. Explicit readback works after expiry without executing effects, validates current target identity, checkpoint structure and actual stored rows, and returns absent only when no checkpoint exists. Unknown commit exceptions propagate without retry; missing/ambiguous readback is not automatic replay authorization.
- Publication admitted while live can finish after lease expiry within transaction_timeout. It does not renew ownership. Heartbeat and invalidation serialize on the same job row. Pause intent arriving first prevents admission; no new pause API or acknowledgement is added.

## Risks / Trade-offs

- Whole-batch publication can exceed a transaction budget: fail and roll back the whole batch, without truncation. No production-size throughput claim.
- Prepared content is in memory, not a durable fetch checkpoint: restart after losing it requires later recovery design.
- The checkpoint is a single first-stage receipt, not an operation ledger or paid-call retry mechanism.
- Existing legacy paths remain operational and unfenced: keep the new publisher disconnected until all subsequent stage/cutover gates pass.

## Migration Plan

No schema/deployment migration. Add a fresh isolated PostgreSQL test database in existing CI. Rollback removes unused foundation code while preserving the legacy import contract. No live jobs are converted.
