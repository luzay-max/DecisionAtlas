## Context

ADR-0005 requires quarantine enforcement before new enqueue/replay. The D1b tables exist; the current API still schedules process-local BackgroundTasks. This slice supplies admission safeguards without claiming durable execution.

## Goals / Non-Goals

Goals: shared transactional quarantine checks, active-workspace serialization, atomic delivery/job/result publication, deterministic replay with no second schedule, and no network while holding admission locks.

Non-goals: independent workers, leases, recovery, stage idempotency, production cutover or pause/resume enablement.

## Decisions

- PostgreSQL uses READ COMMITTED admission transactions and transaction-scoped advisory locks with stable SHA-256-derived keys, first installation then owner scope. Fresh statement snapshots after a lock wait must see the preceding admission's commit. All manual enqueue and legacy start paths use the owner lock. SQLite uses BEGIN IMMEDIATE before reads, serializing admission only; this does not implement the future lifetime worker ownership lock.
- Quarantine lookup uses the strict D1b canonical repository key, including case and .git variants. An owner quarantine covers all sources in the scope. Workspace/source identity disagreement fails closed. Current code has no runtime quarantine mutation API; future quarantine creation/clearance must take the same owner lock. Direct operator SQL requires stopped import writers.
- Provider preflight runs before acquiring admission locks. The write phase rechecks owner, workspace identity/access binding, quarantine and active jobs; binding changes abort for retry.
- A nullable JSON response snapshot is added to the delivery ledger. Store only the public response, never raw payload, signature, token or scheduling instruction. Legacy ledger rows without snapshots fail closed on redelivery pending reconciliation. Unique installation/delivery constraint remains a backstop.
- Validate signatures before delivery lookup. A valid ID is 1–255 visible ASCII characters without spaces; event is bounded printable ASCII. Equal installation/delivery with differing digest/event is rejected. Installation owner binding is reread under its row lock before owner admission.
- Terminal ignored/quarantined outcomes are recorded too. A replay always returns the original snapshot even after activity/quarantine/binding changes. Only a newly committed queued receipt carries an in-process scheduling instruction.
- Legacy start checks quarantine under admission serialization before queued-to-running. This does not fence already-running imports or obsolete binaries; those still require the separate cutover protocol.

## Risks / Trade-offs

- Owner serialization trades concurrency inside a scope for a simple correctness boundary; provider work stays outside the lock. PostgreSQL lock waits use the same 30-second cap as current SQLite busy timeout, without making a worker lease/capacity claim.
- A crash after commit but before scheduling still strands a job until the future durable worker; redelivery deliberately does not replay uncertain execution.
- Binding writers do not yet share the advisory protocol; admission additionally locks/rechecks existing installation/workspace rows. New worker/domain fencing remains future work.
- SQLite admission serialization is separate from cross-process import execution ownership.

## Migration Plan

Migration 0015 adds a nullable response_json column after 0014; historical receipts are preserved without invented responses. Test upgrade/downgrade on isolated databases. Downgrade drops response snapshots, so a real rollback requires stopped writers and reviewed backup/restore. No production application is authorized here.
