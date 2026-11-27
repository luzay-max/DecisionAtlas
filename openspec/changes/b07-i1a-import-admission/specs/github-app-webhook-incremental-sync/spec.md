## ADDED Requirements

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
