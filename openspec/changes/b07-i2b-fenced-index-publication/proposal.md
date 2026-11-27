## Why

The legacy indexer commits chunks per Artifact without ownership fencing or a versioned durable completion record. B07 needs an independently testable index publication boundary before runtime worker activation.

## What Changes

- Add detached immutable index preparation with explicit content, chunker, provider/model/version and effective configuration identity.
- Snapshot the complete workspace Artifact inventory, then publish each prepared index with live ownership and an atomic checkpoint.
- Preserve source receipts through index progress; support exact duplicates, empty indexes and readback of uncertain commits.
- Keep legacy indexing operational and keep the new foundation disconnected from runtime.

## Capabilities

### New Capabilities
- `import-index-publication`: Fenced per-Artifact index publication and versioned completion evidence.

### Modified Capabilities
- `import-artifact-publication`: Preserve and reconcile the first source receipt after index checkpoint advancement.

## Impact

Engine indexing and publication repositories, OpenSpec, focused regression tests and the existing PostgreSQL 17 CI workflow. No schema migration, paid calls, API contract change or worker activation.
