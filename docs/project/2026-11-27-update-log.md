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
