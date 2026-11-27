## Purpose

Define isolated PostgreSQL lease foundations before durable import worker integration.

## Requirements

### Requirement: First claim is explicit and transactional
The lease repository SHALL support PostgreSQL 17 only and SHALL claim at most one due queued b07-v1 job per invocation, only with pristine never-started execution metadata. It SHALL recheck workspace identity, active history quarantine and other active workspace jobs under shared owner admission serialization and workspace/job row locks. It SHALL assign a fresh token and worker identity, increment generation and attempt count, and publish an immutable lease only after commit.

#### Scenario: Workers race for one job
- **WHEN** concurrent callers claim the same eligible job
- **THEN** at most one SHALL receive its lease and no duplicate attempt SHALL be recorded.

#### Scenario: Legacy or previously executed job is present
- **WHEN** a job is legacy, paused, terminal, retried, checkpointed or carries execution evidence
- **THEN** first claim SHALL leave it unchanged and the legacy executor SHALL refuse new-protocol jobs.

#### Scenario: Legacy control or recovery targets a new-protocol job
- **WHEN** a legacy progress, failure, pause/resume or offline-recovery mutation targets b07-v1 metadata
- **THEN** the repository SHALL reject it without changing the new protocol state.

#### Scenario: Quarantine or workspace conflict blocks a candidate
- **WHEN** matching owner/repository quarantine or another active workspace job exists
- **THEN** first claim SHALL leave the candidate unclaimed.

#### Scenario: Uncertain expired work receives a fresh legacy admission
- **WHEN** pause_requested, retry_wait or manual_intervention work exists for the workspace
- **THEN** admission SHALL reject a replacement job rather than bypass unresolved effects.

### Requirement: Lease metadata changes validate fresh locked ownership
Heartbeat SHALL lock the job row before sampling PostgreSQL clock_timestamp in a subsequent statement and SHALL require matching job, worker, token and generation, running or pause_requested status, and an unexpired lease. Expired ownership invalidation SHALL serialize on the same row and clock protocol, advance generation, clear ownership and enter manual_intervention without replay, while preserving checkpoints and pause intent.

#### Scenario: Lease expires during a row lock wait
- **WHEN** heartbeat begins before expiry but obtains the row lock after expiry
- **THEN** heartbeat SHALL refuse renewal using the fresh post-lock time.

#### Scenario: Expired or stale owner returns
- **WHEN** a lease has expired or its generation/token/worker no longer matches
- **THEN** heartbeat SHALL make no job mutation, even without a replacement worker.

#### Scenario: Invalidation races renewal
- **WHEN** invalidation and heartbeat compete for a row
- **THEN** their committed row updates SHALL serialize and invalidation SHALL reread the renewed expiry before acting.

### Requirement: Lease primitives have bounded isolated transactions
The repository SHALL require clean fresh Sessions, READ COMMITTED isolation, explicit positive lock/statement/transaction budgets and caller-selected lease duration. It SHALL reject unsupported backends, avoid pending ORM autoflush before ownership validation, and propagate database/unknown commit errors without automatic replay. This capability SHALL remain disconnected from runtime executors and domain writes.

#### Scenario: Factory returns a dirty or transactional Session
- **WHEN** a caller provides a Session carrying prior reads or pending writes
- **THEN** the primitive SHALL reject it before flushing domain data.

#### Scenario: Local tests lack isolated PostgreSQL
- **WHEN** the dedicated synthetic PostgreSQL URL is absent
- **THEN** backend tests SHALL explicitly skip and evidence SHALL NOT claim PostgreSQL concurrency or GitHub Actions passed.
