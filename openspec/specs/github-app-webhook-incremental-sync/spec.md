## Purpose
Define owner-scoped GitHub App installation binding, webhook-triggered incremental sync, and sync provenance requirements.

## Requirements
### Requirement: GitHub App installations can bind repositories to an owner scope
The system SHALL allow an owner scope to register a GitHub App installation as a repository access source, bind imported repositories to that installation-backed source without changing repository identity, and expose that binding through an admin-facing product flow.

#### Scenario: Installation-backed repository is bound to an owner scope
- **WHEN** an owner scope authorizes a GitHub App installation for a repository
- **THEN** the platform SHALL store that installation as an access source that can be linked to imported workspaces in that owner scope

#### Scenario: Same repository can be bound through different installations in different scopes
- **WHEN** two owner scopes authorize different GitHub App installations for the same repository
- **THEN** the platform SHALL allow each owner scope to bind its own imported workspace without collapsing them into a single shared installation-backed workspace

#### Scenario: Product binding creates installation-backed access source
- **WHEN** an admin binds a repository to a GitHub App installation from the product surface
- **THEN** the platform SHALL create or update the owner-scoped installation-backed access source and return the resulting workspace access-source state

### Requirement: GitHub webhooks can trigger incremental sync for installation-backed workspaces
The system SHALL resolve qualifying GitHub App webhook events into the correct owner-scoped imported workspace and enqueue incremental sync using the existing `since_last_sync` path.

#### Scenario: Qualifying webhook enqueues incremental sync
- **WHEN** a qualifying webhook event arrives for a repository that is bound to an imported workspace through an owner-scoped GitHub App installation
- **THEN** the platform SHALL enqueue incremental sync for that workspace instead of requiring a user to start a rerun manually

#### Scenario: Webhook for unresolved repository does not enqueue blind import
- **WHEN** a webhook event arrives but no installation-backed imported workspace can be resolved in the owning scope
- **THEN** the platform SHALL record an ignored-or-unresolved webhook outcome rather than creating a blind workspace import

#### Scenario: Active sync prevents duplicate webhook-triggered enqueue
- **WHEN** a qualifying webhook event arrives while the target workspace already has an active queued or running sync
- **THEN** the platform SHALL avoid enqueuing a duplicate sync for the same workspace

### Requirement: Installation-backed workspaces expose sync provenance
The system SHALL expose whether the latest workspace update came from manual rerun, manual incremental sync, or webhook-triggered incremental sync so product surfaces can explain current workspace freshness.

#### Scenario: Workspace summary shows latest sync origin
- **WHEN** an imported workspace has completed at least one sync
- **THEN** the platform SHALL expose the latest successful sync origin and timestamp in a reusable summary form

#### Scenario: Workspace summary shows active webhook-triggered sync
- **WHEN** an imported workspace is currently processing a webhook-triggered incremental sync
- **THEN** the platform SHALL expose that active sync state distinctly enough for product surfaces to describe it

#### Scenario: Product shows installation-backed sync source
- **WHEN** the product renders an installation-backed workspace with sync provenance
- **THEN** it SHALL describe the source as GitHub App-backed rather than as anonymous public access

### Requirement: GitHub App sync operations are product-observable
The system SHALL expose GitHub App-backed sync provenance in product-facing summaries so users can distinguish manual full import, manual incremental sync, installation-backed sync, and webhook-triggered sync.

#### Scenario: Latest sync origin is labeled for users
- **WHEN** a workspace has a latest import or sync with a recorded sync origin
- **THEN** the product SHALL display a user-readable sync origin label rather than exposing only the raw internal value

#### Scenario: Webhook sync is visually distinct from manual sync
- **WHEN** the latest or active sync was triggered by a GitHub webhook
- **THEN** the product SHALL describe it as webhook-triggered incremental sync and SHALL NOT present it as a manual rerun

#### Scenario: Installation-backed sync source remains visible
- **WHEN** a workspace is backed by a GitHub App installation access source
- **THEN** the product SHALL show the GitHub App access-source label alongside sync provenance on workspace or import surfaces

### Requirement: GitHub App webhook operations have operator validation guidance
The system SHALL document how an operator configures, validates, and troubleshoots GitHub App webhook-triggered sync without requiring live credentials in default CI.

#### Scenario: Operator validates webhook configuration
- **WHEN** an operator prepares a GitHub App-backed environment
- **THEN** documentation SHALL identify the required webhook endpoint, event type expectations, secret boundary, and a bounded validation path

#### Scenario: Operator can troubleshoot unresolved webhook events
- **WHEN** webhook delivery does not enqueue an incremental sync
- **THEN** documentation SHALL describe likely causes such as missing installation binding, unmatched repository, invalid headers or signature, duplicate active sync, and provider/network failure

#### Scenario: CI remains deterministic
- **WHEN** release validation runs in default CI or local pre-release mode
- **THEN** webhook behavior SHALL be validated through deterministic API/engine tests rather than requiring live GitHub webhook delivery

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

### Requirement: Webhook outcomes are durably replayed without rescheduling
The system SHALL authenticate webhook bodies before lookup and require a non-empty unpadded visible ASCII delivery ID of at most 255 characters. For deliveries with a valid installation identity it SHALL persist the installation/delivery identity, SHA-256 digest, event, disposition, public result snapshot and optional queued job in one transaction. Redelivery SHALL return the recorded snapshot without scheduling another background import. A matching identity with a different digest or event SHALL be rejected. A legacy receipt without a response snapshot SHALL require operator reconciliation rather than enqueue.

#### Scenario: First qualifying delivery
- **WHEN** a verified delivery resolves an authorized installation workspace with no active job or quarantine
- **THEN** one transaction SHALL persist its receipt, queued job and response snapshot and only that first successful call SHALL schedule the job.

#### Scenario: Redelivery after task completion or binding change
- **WHEN** the same verified event and body are redelivered under the same installation and delivery ID
- **THEN** the recorded response SHALL be returned unchanged with no new job or schedule.

#### Scenario: Conflicting delivery identity
- **WHEN** an existing installation/delivery ID is reused with another payload digest or event
- **THEN** the system SHALL return HTTP 400 and SHALL preserve the original receipt and job.

#### Scenario: Missing or invalid delivery ID
- **WHEN** a delivery ID is absent, empty, padded, contains whitespace/control characters or exceeds 255 characters
- **THEN** the system SHALL return HTTP 400 and SHALL create no receipt or job.

#### Scenario: Quarantined or already-active workspace
- **WHEN** a verified webhook targets a quarantined or already-active workspace
- **THEN** the system SHALL persist an ignored response with reason import_history_quarantined or active_sync_exists and SHALL create no job.

#### Scenario: Publication fails before commit
- **WHEN** job or receipt publication fails
- **THEN** the whole transaction SHALL roll back and no background task SHALL be scheduled.

#### Scenario: Installation identity is absent
- **WHEN** a verified event has no installation identity
- **THEN** the system SHALL return an ignored missing_installation_or_repo outcome without creating a job or inventing a ledger installation identity.
