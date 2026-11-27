## Context

ADR-0005 sections 14.5-14.7 and 19 require external computation outside write locks, fenced atomic domain effects and content/model-version identities. I2a supplies bounded fresh-session PostgreSQL transactions and source receipts. The current index_artifact entry point commits internally and indexes every workspace Artifact.

## Goals / Non-Goals

Goals: preserve the legacy entry point, prepare immutable indexes without database access, publish one Artifact at a time under a lease, preserve the complete workspace inventory and prior source receipt, and verify committed effects before reporting a repeat as successful.

Non-goals: runtime worker connection, extraction, provider dispatch/reservation ledgers, automatic replay or recovery, paid calls, pause acknowledgement and production cutover.

## Decisions

- Keep index_artifact unchanged. A separate prepare_artifact_index function accepts detached content and explicit IndexConfig. It calls the embedder once outside any publisher Session. Frozen JSON snapshots isolate mutable output. Validate vector cardinality, dimensions and finite numeric elements and reproduce chunk structure before accepting publication.
- Require explicit provider, model, model version, effective config fingerprint and vector dimension. Include the implemented chunker version, max_chars and overlap in identity. Never derive identity from a credential/cache namespace. Callers must supply truthful provider identity; this unused adapter does not authorize or retry external requests.
- Begin indexing only after verified source publication. Under the same owner/workspace/job lock order, capture all workspace Artifact IDs and exact content fingerprints, not only the source receipt IDs. Persist a bounded manifest plus fixed config in checkpoint_json. Return detached source snapshots after commit. A repeated begin verifies the same inventory and config without advancing progress.
- Extend schema_version 1 with indexing/indexed stages. checkpoint_version is 2 plus the number of completed Artifact units. Preserve artifact_publication unchanged; source receipts continue to identify source version 1. No new database table or global chunk constraint is necessary for this cooperative, disconnected entry point.
- Reuse the publication transaction guard and a shared live-owner admission check. Each index publish verifies source receipt, manifest, current content and config, replaces chunks, and persists a per-Artifact immutable receipt in one bounded transaction. Each logical chunk has one sequential index. Empty results delete old chunks and receive the same durable completion treatment. The stage becomes indexed only when every manifest member has a receipt (including an empty inventory).
- Exact repeated requests compare operation and prepared payload fingerprints and actual chunk IDs/content/metadata/vectors before returning the original receipt without writes. Readback is available after lease loss, never executes effects, and returns absence only for an uncommitted index unit. Unknown commit errors propagate; absence grants no replay authority.

## Risks / Trade-offs

- Large inventory/checkpoints or payloads exceed explicit budgets -> fail and roll back without truncation. This foundation makes no throughput claim.
- Legacy writers do not obey the new locks -> keep this adapter disconnected until the stopped-writer cutover. Reject observed inventory/content changes instead of silently changing the snapshot.
- Provider dispatch outcomes and costs require the later operation ledger -> retain prepared results for publication reconciliation; no automatic provider retries or runtime enablement here.
- JSON checkpoints grow with the bounded inventory -> require explicit checkpoint byte and Artifact limits; a later scale change needs separate design.

## Migration Plan

No migration or live job conversion. Existing source-only checkpoints remain readable; existing legacy indexing remains available. Add an isolated synthetic database to PG17 CI. Rollback removes unused foundation code; no data repair is attempted.
