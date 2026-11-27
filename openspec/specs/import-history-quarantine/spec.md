## Purpose
Define conservative persistence of unverifiable legacy import history before durable worker recovery is implemented.

## Requirements

### Requirement: Legacy import history is quarantined without invented provenance
The migration SHALL preserve existing import jobs and reviewed decisions/source references while creating quarantine records for unverifiable legacy import history. It SHALL NOT assign modern operation fingerprints to historical effects based on current artifact contents.

#### Scenario: Legacy history has one unambiguous repository identity
- **WHEN** every non-empty repository identity value for a workspace resolves to the same supported canonical GitHub `owner/repo` key
- **THEN** the migration SHALL create an active repository-scoped quarantine for that owner scope and canonical repository key.

#### Scenario: Legacy history has missing or conflicting identity evidence
- **WHEN** a workspace has no canonical repository identity, any malformed identity, or conflicting canonical identities across its jobs and workspace fields
- **THEN** the migration SHALL create an active owner-scope quarantine and SHALL NOT choose an arbitrary repository identity.

#### Scenario: Owner-scope quarantine subsumes repository quarantine
- **WHEN** one owner scope has both ambiguous history and otherwise repository-identifiable history
- **THEN** the migration SHALL retain a single active owner-scope quarantine for that scope rather than create narrower active rows that could be mistaken for complete coverage.

### Requirement: Quarantine state and clearance evidence remain consistent
The quarantine schema SHALL require a non-empty owner scope and reason code, a supported scope/status, and scope-kind-consistent repository-key nullability. Repository keys SHALL be non-empty and lowercase. A cleared record SHALL require a timestamp, non-empty operator identity, and non-empty rationale; an active record SHALL have no clearance fields. At most one active quarantine SHALL exist per owner-scope/repository key or per owner scope.

#### Scenario: Operator clearance is recorded completely
- **WHEN** a quarantine changes from active to cleared
- **THEN** the database SHALL require all clearance evidence fields and SHALL permit a later active quarantine for the same scope.

#### Scenario: Duplicate active quarantine is attempted
- **WHEN** a second active quarantine is inserted for the same repository key or owner scope
- **THEN** the database SHALL reject the duplicate.

### Requirement: Unsafe legacy identities block the schema migration
The migration SHALL stop before applying the new schema when any legacy import job lacks a resolvable workspace/owner scope, or GitHub installation IDs are empty, padded, or duplicated.

#### Scenario: Migration finds ambiguous installation identities
- **WHEN** installation IDs are empty, padded, or duplicate across owner scopes
- **THEN** the migration SHALL fail with an operator-actionable diagnostic and SHALL NOT select or merge an installation row arbitrarily.

#### Scenario: Migration finds an unresolved legacy workspace
- **WHEN** a legacy import job has no existing workspace or has no non-empty owner scope
- **THEN** the migration SHALL fail closed rather than create a partial quarantine record.
