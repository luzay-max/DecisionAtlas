## MODIFIED Requirements

### Requirement: Whole-batch publication and checkpoint are atomic
The publisher SHALL create only a first source-batch checkpoint and SHALL commit all Artifact effects, immutable operation identity, receipt and checkpoint version together. Later supported index checkpoints SHALL preserve the original artifact_publication record and source receipt version. Source publish repeats and explicit readback SHALL remain valid after index progress without resetting that progress. It SHALL reject ambiguous historical source identities, incoming duplicates, target mismatch and unsupported checkpoint transitions, without repairing historical data or changing reviewed decisions.

#### Scenario: A late row fails
- **WHEN** one row or checkpoint fails during publication
- **THEN** every batch effect and checkpoint SHALL roll back, preserving prior data.

#### Scenario: Historical identities are ambiguous
- **WHEN** the workspace contains null/blank or duplicated Artifact source identities
- **THEN** publication SHALL refuse the whole batch for operator reconciliation.

#### Scenario: Source receipt after index progress
- **WHEN** index inventory or per-Artifact completion advances the job checkpoint
- **THEN** source repeat/readback SHALL return the original verified source receipt and preserve index progress.
