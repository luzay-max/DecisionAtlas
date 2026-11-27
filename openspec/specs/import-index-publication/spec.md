## Purpose

Define detached versioned indexing and unused PostgreSQL fenced per-Artifact chunk publication with atomic completion evidence.

## Requirements

### Requirement: Index preparation is detached and versioned
The system SHALL expose immutable index preparation without database access. Identity SHALL include workspace and Artifact ID, exact content fingerprint, implemented chunker version and parameters, provider/model/version, dimensions and effective configuration fingerprint. Preparation SHALL validate complete sequential chunk coverage and finite vectors of the configured dimension, snapshot mutable output, skip embedding for empty content, and perform no automatic provider retries.

#### Scenario: Invalid provider output
- **WHEN** a provider returns missing, extra, nonfinite or wrong-dimension vectors
- **THEN** preparation SHALL fail before any chunk or checkpoint write.

#### Scenario: Empty content revision
- **WHEN** a source contains no indexable text
- **THEN** preparation SHALL return a versioned empty result without calling the embedder.

### Requirement: Complete workspace inventory precedes indexing
Index begin SHALL verify committed source publication under live fenced ownership and atomically persist a bounded inventory of every workspace Artifact ID and content fingerprint with one fixed index configuration. It SHALL return detached source snapshots, preserve source receipt identity and reject inventory, content or config drift. Exact repeats SHALL preserve progress. Completion SHALL require a receipt for every inventory member, including an empty inventory.

#### Scenario: Incremental import leaves older sources
- **WHEN** a workspace contains Artifacts outside the current source publication batch
- **THEN** indexing SHALL include those Artifacts in the committed inventory.

#### Scenario: Inventory changes after begin
- **WHEN** an Artifact is added, removed or its content changes
- **THEN** index publication SHALL refuse without altering chunks or checkpoint.

### Requirement: Chunk effects and per-Artifact completion are fenced and atomic
The publisher SHALL reuse bounded clean READ COMMITTED Sessions and owner/workspace/job lock order, sample fresh database time after the job lock, and verify protocol, target, worker/token/generation, live running lease, absence of pause intent, quarantine and workspace exclusivity before mutations. It SHALL atomically replace every chunk for one Artifact with exactly one row per logical chunk and persist the operation/payload identity, chunk IDs and checkpoint version. Empty results SHALL clear old chunks and commit a receipt. Publication SHALL contain no network calls, provider dispatch or caller callbacks. SQLite SHALL be refused.

#### Scenario: Old owner or paused job
- **WHEN** publication admission finds expiry, lost generation or pause intent
- **THEN** it SHALL reject every chunk and checkpoint mutation.

#### Scenario: Index write or checkpoint fails
- **WHEN** a replace or checkpoint update fails, times out or attempts an internal commit or rollback
- **THEN** publication SHALL fail atomically, preserving prior chunks and progress.

#### Scenario: Admitted unit crosses expiry
- **WHEN** a unit is admitted while live and holds the job row lock through expiry
- **THEN** it SHALL finish within its transaction budget and invalidation SHALL serialize and reread the committed progress.

### Requirement: Index receipts support exact repeats and explicit reconciliation
Exact repeated publication under valid ownership SHALL verify actual stored chunk IDs, content, metadata and vectors and return the original immutable receipt without mutation. Identity or payload conflicts SHALL fail. Readback SHALL verify a committed unit after lease loss without executing effects or requiring provider output to be recomputed. Unknown commit errors SHALL propagate without automatic replay. Missing readback SHALL NOT grant provider retry or publication replay authority.

#### Scenario: Concurrent identical index publication
- **WHEN** two valid callers publish the same prepared unit
- **THEN** one replacement and checkpoint increment SHALL occur and both SHALL obtain the same receipt.

#### Scenario: Lost acknowledgement
- **WHEN** a commit acknowledgement is lost
- **THEN** explicit readback SHALL distinguish verified completion, absence and conflicting stored state without recomputation.

### Requirement: Index foundation preserves legacy runtime behavior
The existing index_artifact entry point and its commit/return behavior SHALL remain usable. New publication SHALL remain disconnected from API producers and runtime workers until later provider-operation and stopped-writer cutover requirements are implemented.

#### Scenario: Existing legacy index call
- **WHEN** an existing caller indexes an Artifact
- **THEN** its original interface and committed chunk behavior SHALL remain available.
