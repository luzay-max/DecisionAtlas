"""Local contracts; database locking is verified separately on PostgreSQL 17."""
from dataclasses import FrozenInstanceError, asdict, replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import Workspace
from app.ingest.github_types import GitHubArtifactPayload, GitHubImportResult
from app.ingest.prepared_import import PreparedArtifact, PreparedImport, canonical_json
from app.repositories.import_leases import Lease, LeasePolicy
from app.repositories.import_publication import ImportArtifactPublisher, PublicationConflict


def batch(*, workspace_id=1, content="Synthetic evidence", **changes):
    payload = GitHubArtifactPayload("doc", "README.md", "org/repo", "Readme", content,
                                    None, None, None, {"synthetic": True})
    result = GitHubImportResult(1, {"issue": 0, "pr": 0, "commit": 0, "doc": 1},
                               1, 1, {}, {"general": 1})
    return replace(PreparedImport(workspace_id, "owner", "org/repo", "full", None,
                   (PreparedArtifact.from_payload(payload),), canonical_json(asdict(result))), **changes)


def publisher(factory):
    return ImportArtifactPublisher(factory, LeasePolicy(30, 1000, 2000, 4000),
                                   max_artifacts=10, max_payload_bytes=100_000)


def test_snapshot_is_detached_and_nested_values_cannot_change_it():
    metadata = {"nested": [1]}
    payload = GitHubArtifactPayload("doc", "file", "org/repo", None, "body", None, None, None, metadata)
    snapshot = PreparedArtifact.from_payload(payload)
    metadata["nested"].append(2)
    payload.content = "changed"
    assert snapshot.content == "body"
    assert snapshot.upsert_values(1)["metadata_json"] == {"nested": [1]}
    with pytest.raises(FrozenInstanceError):
        snapshot.content = "changed"
    result = batch().result()
    result.artifact_counts["doc"] = 99
    assert batch().result().artifact_counts["doc"] == 1


def test_operation_fingerprint_is_order_independent_but_covers_content_and_context():
    prepared = batch()
    second = replace(prepared.artifacts[0], source_id="other.md")
    assert replace(prepared, artifacts=(*prepared.artifacts, second)).fingerprint() == replace(
        prepared, artifacts=(second, *prepared.artifacts)).fingerprint()
    for changed in (batch(content="different"), batch(owner_scope="other"),
                    batch(mode="since_last_sync"), batch(workspace_id=2),
                    batch(artifacts=(replace(prepared.artifacts[0], metadata_json='{"changed":true}'),))):
        assert prepared.fingerprint() != changed.fingerprint()


@pytest.mark.parametrize("operation", ["publish", "read_receipt"])
def test_sqlite_rejected_without_sql(operation):
    engine = create_engine("sqlite://")
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    repo = publisher(lambda: Session(engine))
    with pytest.raises(RuntimeError, match="PostgreSQL 17"):
        if operation == "publish":
            repo.publish(Lease("job", "worker", "token", 1, datetime.now(UTC)), operation_key="source", batch=batch())
        else:
            repo.read_receipt("job", operation_key="source", batch=batch())
    assert statements == []
    engine.dispose()


@pytest.mark.parametrize("kind", ["pending", "identity", "transaction"])
def test_dirty_session_cannot_flush_before_fence(kind):
    engine = create_engine("sqlite://")
    Workspace.__table__.create(engine)
    session = Session(engine, expire_on_commit=False)
    workspace = Workspace(slug="synthetic", name="Synthetic")
    if kind == "pending":
        session.add(workspace)
    elif kind == "identity":
        session.add(workspace)
        session.commit()
    else:
        session.begin()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    with pytest.raises(RuntimeError, match="fresh.*Session"):
        publisher(lambda: session).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)),
                                          operation_key="source", batch=batch())
    assert statements == []
    engine.dispose()


@pytest.mark.parametrize("change", [
    {"artifacts": ()}, {"workspace_id": True}, {"owner_scope": " owner"},
    {"mode": "unknown"}, {"result_json": "[]"},
])
def test_invalid_batch_never_opens_session(change):
    def forbidden():
        pytest.fail("Invalid batch must not open a transaction")
    with pytest.raises((ValueError, PublicationConflict)):
        publisher(forbidden).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)),
                                     operation_key="source", batch=batch(**change))


@pytest.mark.parametrize("key", ["", " ", " padded", "x" * 129, None])
def test_invalid_operation_key_never_opens_session(key):
    def forbidden():
        pytest.fail("Invalid key must not open a transaction")
    with pytest.raises(ValueError):
        publisher(forbidden).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)),
                                     operation_key=key, batch=batch())


def test_duplicate_source_and_explicit_batch_budgets_fail_before_transaction():
    def forbidden():
        pytest.fail("Invalid batch must not open a transaction")
    prepared = batch()
    with pytest.raises(PublicationConflict, match="duplicate"):
        publisher(forbidden).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)),
                                     operation_key="source", batch=replace(prepared, artifacts=prepared.artifacts * 2))
    with pytest.raises(ValueError, match="byte budget"):
        ImportArtifactPublisher(forbidden, LeasePolicy(30, 1000, 2000, 4000), max_artifacts=10,
                                max_payload_bytes=1).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)),
                                                             operation_key="source", batch=prepared)
    with pytest.raises(ValueError, match="batch budget"):
        publisher(forbidden).publish(Lease("job", "worker", "token", 1, datetime.now(UTC)), operation_key="source",
                                     batch=replace(prepared, artifacts=prepared.artifacts * 11))
