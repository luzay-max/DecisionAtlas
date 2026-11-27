# 2026-11-27 Development Update

## B07-D1b legacy import-history quarantine schema

- Continued the existing `feat/b07-d1b-history-quarantine-schema` branch from `main@068f259`.
- Added OpenSpec change `2026-11-27-b07-d1b-import-history-quarantine` and synced the `import-history-quarantine` and GitHub webhook delivery identity requirements into the main specs.
- Reviewed and verified the branch's existing migration foundation: conservative legacy-history quarantine backfill, strict repository identity normalization, installation-ID preflight, webhook delivery uniqueness and digest constraints, plus downgrade coverage.
- Fixed the SQLite migration test fixture to save the workspace ID before its ORM session closes.
- Focused validation: `tests/db/test_b07_d1b_quarantine_schema.py` and `tests/test_repository_identity.py` — **43 passed**.
- PostgreSQL 17 integration file — **1 skipped** because `DECISIONATLAS_PG17_CI_URL` is only supplied by the isolated CI service database; no local/customer database was used.
- `openspec validate --all --strict` — **66 passed, 0 failed**.
- Governance protocol status remains advisory **caution** with `drift_detected` due repeated-postmortem similarity signals across historical docs. The signal was reviewed; cited passages are unrelated prior import, security, validation, or documentation lessons, and no matching B07-D1b implementation defect was identified. Preserve this caution in the handoff rather than editing unrelated history to silence it.

## Boundaries and follow-up

- This change supplies schema support only. Runtime quarantine enforcement at enqueue/claim, webhook handler deduplication, durable worker execution/recovery, SQLite worker ownership, and production cutover remain separate work and are not enabled by this branch.
- PostgreSQL 17 evidence must still be obtained from the exact branch head in CI before merge review.
- No push, pull request creation, merge, production migration, deployment, or worker enablement was performed.

## B07-I1a transactional import admission and webhook replay

- Implemented the separately approved admission slice on the existing `feat/b07-d1b-history-quarantine-schema` branch under OpenSpec change `b07-i1a-import-admission`.
- Manual enqueue and webhook enqueue now enforce active owner/repository history quarantine. The legacy background executor rechecks quarantine before changing a queued job to running and parks blocked work without invoking import providers.
- Admission uses PostgreSQL READ COMMITTED transactions with transaction-scoped installation/owner advisory locks, or SQLite `BEGIN IMMEDIATE`. Quarantine and current active-job checks share the publishing transaction. This is admission serialization, not a worker lease or SQLite lifetime execution-ownership protocol.
- Provider preflight stays outside admission locks. Workspace identity, source binding and quarantine are rechecked before publication; changes during preflight reject admission for retry. Repository spelling is canonicalized, with legacy case-compatible workspace/token/success lookup and fail-closed handling of ambiguous duplicate identities.
- Webhook signature verification precedes receipt lookup. Invalid delivery IDs and conflicting payload/event reuse are rejected. Receipt, public response snapshot and optional job commit together; redelivery returns the recorded snapshot without a second schedule, even after job completion or binding changes. Ignored/quarantined installation outcomes are durable too.
- Added migration `0015_webhook_response`: historical receipts receive no invented outcome; missing snapshots require operator reconciliation. Upgrade/downgrade preservation is tested on isolated SQLite databases. No deployment database was migrated.
- Focused import/API/SQLite concurrency/migration/identity suite: **150 passed, 1 skipped**. Final full Engine suite on the completed code: **703 passed, 10 skipped**; one Pydantic field-alias warning arose in the existing bootstrap/model test path.
- Full-suite temporary outputs must be outside the checkout: evidence-export safety checks and governance fixture Git discovery intentionally behave differently inside a live repository. Repeating the full suite in a fresh external temporary directory resolved the first run's seven path-related failures without modifying those safeguards.
- `openspec validate --all --strict`: **67 passed, 0 failed**. Main specs are synchronized with this change; `git diff --check` passes.
- Added isolated PostgreSQL 17 concurrency/quarantine/replay/rollback coverage to the existing Ubuntu PostgreSQL CI lane, including a repeatable-read connection default overridden by admission. **Not executed locally:** no dedicated CI URL was supplied and the Docker daemon is unavailable. Exact-head PostgreSQL CI evidence remains required before merge review.
- Governance remains advisory **caution**, diff **pass**, drift **drift_detected**. Historical similarity evidence was reviewed as recorded in the D1b handoff; no governance/history rewrite was used to suppress it.
- The existing `.codegraph/.gitignore` edit is preserved and excluded from this slice. CodeGraph's repeated internal `statInode` failure required native source inspection.
- No remote push/PR/merge, worker enablement, paid provider call, production cutover or pause/resume flag change occurred. Process-local scheduling can still lose execution after enqueue commit; independent workers, leases, stage idempotency and recovery remain subsequent B07 slices.

## B07-I1b PostgreSQL first-claim and lease foundations

- Implemented the explicitly approved slice on the current local branch under OpenSpec change `b07-i1b-import-leases`; synchronized the new `import-job-leases` main spec. No schema migration or dependency change was needed.
- Added an unused lease repository with immutable ownership snapshots, clean repository-owned Sessions, READ COMMITTED isolation and explicit caller-supplied lock/statement/transaction timeouts. PostgreSQL transaction_timeout bounds stalled transactions; no production timing defaults or throughput claims were introduced.
- Bounded first-claim discovery considers only due queued b07-v1 jobs. Each candidate takes the existing owner admission lock, workspace lock and SKIP LOCKED job lock, then rechecks pristine execution metadata, canonical workspace identity, history quarantine and competing workspace work. Every successful first claim increments generation/attempt and assigns an opaque token; no legacy promotion or retry/recovery claim exists.
- Heartbeat and expiry invalidation lock the job row before a separate fresh clock_timestamp statement. Expired or mismatching owners cannot renew. Invalidation advances generation, clears ownership and parks work in manual_intervention, preserving checkpoint and pause intent without replay.
- Legacy start, progress/control, failure and offline-recovery mutation paths reject new-protocol metadata. Admission recognizes pause_requested/retry_wait/manual_intervention as blocking, preventing an uncertain expired job from being bypassed by a fresh legacy import.
- Existing timezone-naive audit columns receive explicit UTC-naive values; aware lease timestamps use the PostgreSQL clock. This avoids session-timezone casts changing the apparent start time.
- Tests were added before implementation; the initial local test run failed collection because the new repository did not yet exist. Focused legacy/import/lease regression then passed **143 tests**. Final full Engine regression: **773 passed, 34 skipped**, using a fresh external temporary directory. The 24 new backend tests skip without their dedicated synthetic database URL; these skips do not prove PostgreSQL 17 correctness.
- Docker was unavailable, but installed PostgreSQL **18.1** binaries enabled a separate temporary loopback-only instance on port 55487, with fresh databases and no use of application/customer databases. The final combined lease contract/backend run passed **83 tests** (59 local contracts + 24 PostgreSQL cases), including concurrent claims, locked-row skipping, quarantine lock waits, expiry crossing a row-lock wait, stale generation, pause preservation, heartbeat/invalidation serialization, transaction/lock timeout rollback and lost commit acknowledgement without replay. PG18 execution required an explicit compatibility-test opt-in; it is supplemental and does **not** satisfy the PostgreSQL 17 acceptance gate.
- The first PostgreSQL pass exposed fixture timezone comparison and cross-connection SQL trace assertions; those fixtures were corrected. The expiry-wait case now proves the waiting statement timestamp predates expiry while fresh post-lock time is later. UTC audit normalization was corrected in implementation too. Final tests above include these fixes.
- The temporary PostgreSQL instance was stopped after verification; its disposable data/logs remain outside the checkout for inspection.
- `openspec validate --all --strict`: **69 passed, 0 failed**. `git diff --check` passed. Governance remains advisory **caution**, diff **pass**, drift **drift_detected**; historical similarity evidence remains as disclosed for D1b/I1a, without rewriting unrelated history.

## GitHub Actions evidence and synchronization boundary

- Read-only GitHub queries found open draft **PR #62**, `feat(queue): B07-D1b history quarantine schema`, with remote head `903a5ffed4af83f02ef9812e7e3337f597f244c6`. Historical CI and PostgreSQL 17 workflows succeeded for that remote head (runs `42997656403` and `42997656531`). They do **not** test local I1a or I1b code.
- A fetch revealed the same remote branch has **33 commits absent from the local branch**, largely D1b identity/constraint and migration test hardening. The two existing local commits were preserved. Automatic approval review rejected the attempted local synchronization merge because explicit authorization for this batch of remote commits was absent. The merge did not execute; no conflict resolution, cherry-pick or other workaround was attempted.
- Added lease tests and their dedicated disposable database to `.github/workflows/ci-ubuntu-postgres17.yml`. **No GitHub Actions test of this delivery has run**: no push, workflow dispatch, PR update or remote merge was performed. Separate authorization to synchronize and push this branch is needed before exact-commit CI evidence can be obtained through PR #62.
- This remains foundation delivery only: no independent worker, provider execution, domain-write fencing adapter, SQLite lifetime ownership lock, automatic replay, pause/resume enablement or production operation. The user's pre-existing `.codegraph/.gitignore` edit was preserved and excluded from the scoped commit.

## Authorized feature-branch synchronization and Actions validation

- After the local delivery, the maintainer explicitly authorized synchronizing/pushing this feature branch and inspecting GitHub Actions. Merged remote head `903a5ff` normally into the current branch as `ba1bebd`; preserved local implementation commits and the user's `.codegraph/.gitignore` edit. No main-branch merge or force push is involved.
- Integration checks exposed two I1a test fixtures that omitted owner_scope, now required by the remote ledger constraints. Added their existing synthetic owner identity without weakening constraints or changing application behavior.
- The earlier statement that no Actions ran describes the pre-push delivery only. The synchronized branch is now being submitted to existing draft PR #62 for actual Windows CI and Ubuntu/PostgreSQL 17 validation; inspect exact-head workflow results before claiming those gates passed.
