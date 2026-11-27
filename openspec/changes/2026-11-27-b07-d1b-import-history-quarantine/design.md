## Scope and invariants

This change adds durable schema needed for the later B07 worker protocol. It does not make a worker claim jobs, gate enqueue/claim on quarantine, change webhook handling, or enable pause/resume.

- Never infer source provenance for old decisions or source references from current repository contents.
- Keep existing import jobs and reviewed domain rows intact; retain legacy jobs as `protocol_version = legacy`.
- Use one strict canonicalization function for GitHub HTTPS URLs and `owner/repo` shorthand. Reject credentials, other hosts, ports, query/fragment, malformed paths, and ambiguous values.
- Scope a quarantine to a repository only when all identity evidence for that workspace is unambiguous and consistent. Otherwise quarantine the owner scope; owner-scope quarantine subsumes narrower rows for the same scope.
- Require clearance status, operator identity, timestamp, and non-empty rationale to agree as one complete state. Permit only one active quarantine per repository or owner scope.
- Identify a webhook delivery by `(installation_id, delivery_id)` and store a lowercase SHA-256 digest plus bounded routing/disposition metadata, never the raw request body.
- Fail closed on unresolved workspace/owner identity and empty, padded, or duplicate globally unique GitHub installation IDs.

## Migration and rollback

Migration `0014_b07_d1b_quarantine` follows `0013_import_job_lifecycle`. It preflights legacy rows before creating the new tables, conservatively backfills quarantine rows, then adds the global installation-ID uniqueness constraint and webhook ledger. SQLite and PostgreSQL 17 are both supported for the schema contract.

Downgrade restores the prior schema by dropping the quarantine and delivery-ledger tables and removing the installation-ID uniqueness index. That also discards records written only to those new tables. This migration has no production rollout approval; any future operational rollback after the ledger or quarantine tables contain live records requires a separately reviewed backup/restore plan.

## Verification boundary

Tests prove migration/backfill and database constraints on isolated databases, including PostgreSQL 17. They do not prove runtime quarantine enforcement, webhook handler deduplication, durable worker recovery, production deployment safety, or live GitHub delivery behavior.
