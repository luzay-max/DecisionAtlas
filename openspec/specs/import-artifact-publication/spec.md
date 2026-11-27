## Purpose

Define unused PostgreSQL first-source-batch publication with fenced effects and an atomic checkpoint.

## Requirements

### Requirement: Preparation preserves the legacy import contract
The importer SHALL expose an immutable prepared source batch without Artifact writes and SHALL preserve import_repo's existing entry point, complete-source visibility, return values and progress callbacks. Publication SHALL perform no network/provider calls.

#### Scenario: Prepare without publishing
- **WHEN** all source fetches and coverage validation complete
- **THEN** the caller SHALL receive detached snapshots and the database SHALL contain no new source effects.

#### Scenario: Existing legacy caller imports
- **WHEN** import_repo is called through its original interface
- **THEN** its batch commit, zero pre-write callback, per-row progress and result SHALL remain available.

### Requirement: All source effects require locked live ownership
The PostgreSQL publisher SHALL own a fresh clean READ COMMITTED Session with explicit bounded lock/statement/transaction budgets. It SHALL lock owner/workspace/job in that order, sample clock_timestamp separately after the job lock, validate matching b07-v1 ownership and live running state without pause intent, and recheck quarantine, target identity and workspace exclusivity before domain writes. SQLite SHALL be rejected.

#### Scenario: Lease expires while waiting
- **WHEN** a caller obtains the job lock only after expiry
- **THEN** it SHALL write neither Artifacts nor checkpoint.

#### Scenario: Old owner or pause intent is present
- **WHEN** generation/token/worker differs or pause intent precedes publication admission
- **THEN** publication SHALL refuse without domain mutation.

#### Scenario: Admitted transaction crosses expiry
- **WHEN** a live owner admits a bounded publication and expiry occurs before commit
- **THEN** it SHALL commit atomically within its budget and invalidation SHALL wait and reread the committed checkpoint.

### Requirement: Whole-batch publication and checkpoint are atomic
The publisher SHALL create only a first source-batch checkpoint and SHALL commit all Artifact effects, immutable operation identity, receipt and checkpoint version together. Later supported index checkpoints SHALL preserve the original artifact_publication record and source receipt version. Source publish repeats and explicit readback SHALL remain valid after index progress without resetting that progress. It SHALL reject ambiguous historical source identities, incoming duplicates, target mismatch and unsupported checkpoint transitions, without repairing historical data or changing reviewed decisions.

#### Scenario: A late row fails
- **WHEN** one row or checkpoint fails during publication
- **THEN** every batch effect and checkpoint SHALL roll back, preserving prior data.

#### Scenario: Historical identities are ambiguous
- **WHEN** the workspace contains null/blank or duplicated Artifact source identities
- **THEN** publication SHALL refuse the whole batch for operator reconciliation.

#### Scenario: Source receipt after index progress
- **WHEN** index inventory or per-Artifact completion advances the job checkpoint
- **THEN** source repeat/readback SHALL return the original verified source receipt and preserve index progress.

### Requirement: Duplicate publication and uncertain outcomes are explicit
The publisher SHALL bind a job-scoped operation key to the canonical prepared batch fingerprint and return only immutable receipts after commit. Exact repeats under valid ownership SHALL return the persisted receipt without mutation. Conflicts SHALL fail. Unknown commit errors SHALL propagate without automatic retries; explicit readback SHALL validate target, checkpoint identity and published rows, including after ownership expiry, without executing effects. Absent readback SHALL NOT authorize automatic replay.

#### Scenario: Two requests publish one prepared batch
- **WHEN** concurrent callers submit the same operation and batch under the same valid lease
- **THEN** exactly one effect set and checkpoint SHALL exist and both callers SHALL receive the same receipt.

#### Scenario: Same operation key changes payload
- **WHEN** a request reuses an operation key with different prepared content
- **THEN** the existing checkpoint and Artifacts SHALL remain unchanged and the request SHALL fail.

#### Scenario: Commit acknowledgement is lost
- **WHEN** the connection fails around commit
- **THEN** no implicit replay SHALL occur and explicit readback SHALL distinguish a verified receipt, absence and conflicting or unverifiable state.

### Requirement: Foundation remains disconnected from runtime
The new publisher SHALL remain unused by runtime workers/API producers. Existing jobs SHALL remain legacy; no worker, automatic replay, pause/resume enablement or production migration SHALL occur as part of this capability.

#### Scenario: Existing API enqueues a job
- **WHEN** a normal import is admitted
- **THEN** its existing legacy execution contract SHALL remain in effect.
