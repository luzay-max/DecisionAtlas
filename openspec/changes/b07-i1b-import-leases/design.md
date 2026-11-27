## Context

The branch already has lifecycle metadata and transactional admission. New producers still create legacy jobs, and the legacy executor has unfenced intermediate commits. User approval covers I1b foundations only; ADR-0005 sections 14, 19 and 20 define the protocol.

## Goals / Non-Goals

Goals: isolated PostgreSQL ownership transitions, fresh post-lock clock checks, quarantine/workspace serialization, explicit test evidence and honest backend limitations.

Non-goals: worker polling/entrypoint, legacy conversion, retry_wait claim, recovery replay, general domain-write transaction API, SQLite ownership, production timing values or runtime switches.

## Decisions

- Own a fresh Session per transaction and return immutable lease snapshots only after commit. Reject a supplied factory returning a dirty, identity-populated or already transactional Session. Internal primitives never hand a Session to providers or domain repositories.
- Require caller-supplied positive lock/statement/transaction budgets and lease TTL. PostgreSQL 17 transaction_timeout bounds the whole transaction, including client stalls. Test values are synthetic evidence, not deployed defaults. Rollback/raise on database or unknown commit errors; never automatically retry.
- Discovery reads a bounded candidate window without row locks. Each candidate uses a separate READ COMMITTED transaction, takes the shared owner advisory lock, locks its workspace, then locks its job with SKIP LOCKED. This follows admission lock order and avoids accumulating owner locks across candidates. Recheck workspace owner/identity, quarantine, other active workspace jobs, due time and pristine protocol fields before claim. Bounded scanning can defer later candidates; no fairness promise.
- Only queued b07-v1 jobs with zero attempts/generation/checkpoints/counts and no execution/lease/pause/failure evidence are first-claim eligible. Existing legacy jobs cannot be promoted by this module. Legacy start/control/failure/offline-recovery mutations reject new-protocol jobs. Admission read helpers treat pause_requested/retry_wait/manual_intervention as blocking, so expired uncertain work cannot be bypassed with a new legacy job.
- After acquiring the job row lock, issue a separate SELECT clock_timestamp(). Heartbeat requires full job/worker/token/generation equality, running or pause_requested state, and strict unexpired comparison. It preserves pause intent. Expiry invalidation uses the same row lock and fresh clock, increments generation, clears ownership and enters manual_intervention while preserving checkpoint and pause information. It never assigns a new executor or requeues.
- This module fences lease metadata transitions only. General domain units, checkpoint publication, unknown provider outcomes and safe retry need I2/I3; connecting run_github_import here would be unsafe.
- Existing timezone-naive audit columns receive explicit UTC-naive values; timezone-aware lease columns use the database clock directly. Synthetic tests use a non-UTC database timezone too.

## Risks / Trade-offs

- Owner admission serialization can reduce concurrency; bounded windows and transactions contain contention, with no production capacity claim.
- Direct SQL and obsolete binaries do not cooperate with the protocol; stopped-writer cutover remains mandatory before runtime use.
- PostgreSQL CI requires a dedicated fresh synthetic database. Missing local PG/Docker is an explicit evidence gap, not a passing concurrency result.
- PostgreSQL 18 may be used only with an explicit test opt-in for supplemental local compatibility evidence; the CI target and required acceptance remain PostgreSQL 17. A local PG18 result cannot replace exact-commit PG17 CI.

## Migration Plan

No schema or runtime migration. Add tests to a separate disposable CI database. Keep API jobs legacy and worker disabled. Rollback removes unused code/tests; no live job conversion is authorized.
