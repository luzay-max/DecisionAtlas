## 1. Index publication foundation

- [x] 1.1 Add immutable versioned preparation with vector and chunk validation; preserve the legacy indexer.
- [x] 1.2 Implement bounded full-workspace manifest and fenced per-Artifact publication with empty-result and duplicate semantics.
- [x] 1.3 Extend checkpoint validation and preserve source receipts through index stages; add explicit uncertain-commit readback.

## 2. Verification and delivery

- [x] 2.1 Add local contracts and isolated PostgreSQL race/failure regressions; wire PG17 CI.
- [x] 2.2 Run focused and full regression checks, validate OpenSpec, and record evidence.

Delivery: push the current feature branch, update the draft PR and follow exact-commit GitHub Actions through completion. Record remote run outcomes in the PR so they refer to the tested commit without creating a new untested evidence-only commit.
