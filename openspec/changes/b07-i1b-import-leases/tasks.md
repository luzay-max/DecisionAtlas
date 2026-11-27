## 1. Protocol and tests

- [x] 1.1 Define the approved bounded first-claim/renewal/invalidation contract and runtime boundaries.
- [x] 1.2 Add contract tests and isolated PostgreSQL race tests before implementation.

## 2. Implementation

- [x] 2.1 Implement fresh-session PostgreSQL first-claim and immutable ownership snapshots.
- [x] 2.2 Implement fresh post-lock heartbeat and expired ownership invalidation.
- [x] 2.3 Guard legacy starts against new-protocol jobs and wire isolated PostgreSQL CI tests.

## 3. Verification and handoff

- [x] 3.1 Run focused/full Engine regression, OpenSpec validation and governance checks.
- [x] 3.2 Review diff, synchronize main spec, record actual local/PG/Actions evidence, and commit scoped changes locally.
