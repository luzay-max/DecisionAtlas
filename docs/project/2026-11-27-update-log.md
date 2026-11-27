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
