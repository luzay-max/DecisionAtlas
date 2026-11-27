## ADDED Requirements

### Requirement: Runtime admission enforces history quarantine
Manual enqueue, webhook enqueue and legacy queued-job start SHALL check active owner-scope and canonical repository quarantine under the same transaction serialization as admission. The system SHALL reject ambiguous repository/workspace identities and SHALL NOT clear quarantine or change reviewed domain evidence automatically.

#### Scenario: Manual admission is quarantined
- **WHEN** an active owner or matching repository quarantine exists
- **THEN** manual enqueue SHALL return HTTP 409 with reason code import_history_quarantined and SHALL create no job.

#### Scenario: Repository spelling cannot bypass quarantine
- **WHEN** an equivalent repository uses uppercase, HTTPS, a .git suffix, another job ID or another access source
- **THEN** the same canonical quarantine SHALL block enqueue.

#### Scenario: Legacy background task starts after quarantine
- **WHEN** an existing queued task is invoked after quarantine becomes active
- **THEN** it SHALL NOT call import providers or publish domain effects and SHALL remain queued for operator disposition.

#### Scenario: Admission races another enqueue
- **WHEN** two manual or webhook requests target the same workspace concurrently
- **THEN** transaction serialization SHALL admit at most one active job.
