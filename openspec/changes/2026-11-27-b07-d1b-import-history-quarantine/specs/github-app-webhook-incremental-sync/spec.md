## ADDED Requirements

### Requirement: Webhook delivery identity is durably representable without raw payload storage
The schema SHALL represent a GitHub webhook receipt by its globally unique installation ID and delivery ID, and SHALL retain event name, payload SHA-256 digest, disposition, optional owner scope/job association, and receive/process timestamps without storing the raw request body.

#### Scenario: A duplicate delivery identity is inserted
- **WHEN** a delivery is recorded with an installation ID and delivery ID already present
- **THEN** the database SHALL reject the duplicate regardless of whether the payload digest is the same or different.

#### Scenario: A delivery digest has an invalid stored representation
- **WHEN** a delivery record has a digest that is not exactly 64 lowercase characters
- **THEN** the database SHALL reject the record.

#### Scenario: Installation identity is duplicated across scopes
- **WHEN** two owner scopes attempt to store the same GitHub App installation ID
- **THEN** the migration SHALL fail closed instead of treating the platform-global installation as two independent identities.

This requirement defines schema support only. Runtime webhook deduplication and enqueue behavior remain separate work.
