"""Index write units on a new isolated synthetic PostgreSQL database."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from threading import Barrier, Event
import time

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session

from app.db.models import Artifact, ArtifactChunk, Decision, ImportHistoryQuarantine, ImportJob, SourceRef
from app.indexing.embedder import FakeEmbedder
from app.indexing.prepared_index import IndexSource, fingerprint, prepare_artifact_index
from app.repositories.artifact_chunks import ArtifactChunkRepository
from app.repositories.import_index_publication import ImportIndexPublisher
from app.repositories.import_leases import ImportLeaseRepository
from app.repositories.import_publication import PublicationConflict, PublicationOwnershipLost
from test_import_index_publication import config
from test_import_publication_pg17 import policy, seed, wait_for_lock


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("DECISIONATLAS_INDEX_PG17_CI_URL", "")
    if not url:
        pytest.skip("Index tests require a fresh dedicated synthetic PostgreSQL database")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("Index tests require explicit PostgreSQL psycopg")
    engine = create_engine(url, isolation_level="REPEATABLE READ")
    with engine.connect() as connection:
        upper = 190000 if os.getenv("DECISIONATLAS_INDEX_ALLOW_PG18_COMPAT") == "1" else 180000
        assert 170000 <= int(connection.scalar(text("SHOW server_version_num"))) < upper
        assert not inspect(connection).get_table_names(), "Refuse an existing application/test database"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        command.upgrade(Config("alembic.ini"), "head")
    yield engine
    engine.dispose()


@pytest.fixture
def database(pg_engine):
    with pg_engine.begin() as connection:
        for table in ("source_refs", "decisions", "artifact_chunks", "artifacts", "import_history_quarantines", "import_jobs", "workspaces"):
            connection.execute(text(f"DELETE FROM {table}"))
    return pg_engine


def publisher(engine, *, factory=None, limits=None, **changes):
    budgets = dict(max_artifacts=20, max_payload_bytes=100_000, max_chunks=100,
                   max_index_payload_bytes=100_000, max_checkpoint_bytes=100_000)
    return ImportIndexPublisher(factory or (lambda: Session(engine)), policy(**changes), **(budgets | (limits or {})))


def setup_index(engine, *, count=2, history=None, empty=False):
    lease, batch = seed(engine, count=count)
    if empty:
        batch = replace(batch, artifacts=tuple(replace(item, content="") for item in batch.artifacts))
    repo = publisher(engine)
    source_receipt = repo.publish(lease, operation_key="source", batch=batch)
    if history is not None:
        with Session(engine) as session:
            session.add(Artifact(workspace_id=batch.workspace_id, type="doc", source_id="history.md",
                                 repo="org/repo", content=history))
            session.commit()
    sources = repo.begin(lease, source_key="source", batch=batch, config=config())
    return lease, batch, repo, sources, source_receipt


def prepare(source):
    return prepare_artifact_index(source=source, config=config(), embedder=FakeEmbedder())


def snapshot(engine):
    with Session(engine) as session:
        job = session.scalar(select(ImportJob))
        chunks = session.scalars(select(ArtifactChunk).order_by(ArtifactChunk.id)).all()
        return job.checkpoint_version, job.checkpoint_json, [
            (row.id, row.artifact_id, row.chunk_index, row.content, row.embedding, row.metadata_json) for row in chunks
        ]


def test_full_workspace_inventory_and_source_receipt_survive_index_progress(database):
    lease, batch, repo, sources, source_receipt = setup_index(database, history="Older incremental source")
    assert len(sources) == 3 and len(source_receipt.artifact_ids) == 2
    baseline = snapshot(database)
    assert baseline[0] == 2 and baseline[1]["stage"] == "indexing"
    assert repo.begin(lease, source_key="source", batch=batch, config=config()) == sources
    assert snapshot(database) == baseline
    for index, source in enumerate(sources):
        assert repo.read_index_receipt("job", source_key="source", batch=batch, source=source, config=config()) is None
        receipt = repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(source))
        assert receipt.checkpoint_version == 3 + index and len(receipt.chunk_ids) == 1
        committed = snapshot(database)
        assert repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(source)) == receipt
        assert repo.read_index_receipt("job", source_key="source", batch=batch, source=source, config=config()) == receipt
        assert repo.publish(lease, operation_key="source", batch=batch) == source_receipt
        assert repo.read_receipt("job", operation_key="source", batch=batch) == source_receipt
        assert snapshot(database) == committed
    assert snapshot(database)[1]["stage"] == "indexed"


@pytest.mark.parametrize("count", [0, 1])
def test_empty_inventory_or_content_has_durable_completion(database, count):
    lease, batch, repo, sources, _ = setup_index(database, count=count, empty=True)
    if count:
        with Session(database) as session:
            ArtifactChunkRepository(session).replace_for_artifact(sources[0].artifact_id, [
                {"chunk_index": 0, "content": "Old", "embedding": [1, 2], "metadata_json": {}}
            ])
            session.commit()
        receipt = repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
        assert receipt.chunk_ids == ()
        assert repo.read_index_receipt("job", source_key="source", batch=batch, source=sources[0], config=config()) == receipt
    current = snapshot(database)
    assert current[0] == 2 + count and current[1]["stage"] == "indexed" and current[2] == []


def test_concurrent_exact_duplicates_replace_once(database):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    prepared = prepare(sources[0])
    gate = Barrier(2, timeout=5)
    def invoke():
        gate.wait()
        return repo.publish_index(lease, source_key="source", batch=batch, prepared=prepared)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: invoke(), range(2)))
    assert results[0] == results[1]
    assert snapshot(database)[0] == 3 and len(snapshot(database)[2]) == 1


@pytest.mark.parametrize("operation", ["begin", "publish"])
@pytest.mark.parametrize("change", ["expired", "generation", "token", "worker", "pause", "terminal", "legacy"])
def test_ineligible_owner_writes_nothing(database, change, operation):
    lease, batch, repo, sources, _ = setup_index(database)
    before = snapshot(database)
    changes = {
        "expired": "lease_expires_at=clock_timestamp()-interval '1 second'",
        "generation": "lease_generation=lease_generation+1", "token": "lease_token='replacement'",
        "worker": "worker_id='replacement'", "pause": "status='pause_requested',pause_requested_at=clock_timestamp()",
        "terminal": "status='succeeded'", "legacy": "protocol_version='legacy'",
    }
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET " + changes[change]))
    with pytest.raises((PublicationOwnershipLost, PublicationConflict)):
        if operation == "begin":
            repo.begin(lease, source_key="source", batch=batch, config=config())
        else:
            repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    assert snapshot(database) == before


@pytest.mark.parametrize("change", ["add", "delete", "content", "config", "wrong_workspace", "wrong_content"])
def test_inventory_content_and_config_drift_are_rejected(database, change):
    lease, batch, repo, sources, _ = setup_index(database, history="Historical source")
    prepared = prepare(sources[-1])
    with Session(database) as session:
        if change == "add":
            session.add(Artifact(workspace_id=batch.workspace_id, type="doc", source_id="new.md", repo="org/repo", content="New"))
        elif change == "delete":
            session.delete(session.get(Artifact, sources[-1].artifact_id))
        elif change == "content":
            session.get(Artifact, sources[-1].artifact_id).content = "Changed"
        session.commit()
    if change == "config":
        prepared = replace(prepared, config=config(model_version="v2"))
    elif change == "wrong_workspace":
        prepared = replace(prepared, source=replace(prepared.source, workspace_id=batch.workspace_id + 1))
    elif change == "wrong_content":
        prepared = prepare(replace(prepared.source, content="Forged content"))
    before = snapshot(database)
    with pytest.raises(PublicationConflict):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepared)
    assert snapshot(database) == before


@pytest.mark.parametrize("change", ["quarantine", "competing", "owner", "repo", "mode", "checkpoint"])
def test_target_and_recovery_gates_precede_writes(database, change):
    lease, batch, repo, sources, _ = setup_index(database)
    with Session(database) as session:
        if change == "quarantine":
            session.add(ImportHistoryQuarantine(owner_scope="owner", scope_kind="repository",
                        canonical_repo_key="org/repo", reason_code="synthetic_history"))
        elif change == "competing":
            session.add(ImportJob(job_id="other", workspace_id=batch.workspace_id, repo="org/repo", status="manual_intervention"))
        else:
            statements = {"owner": "UPDATE workspaces SET owner_scope='other'",
                          "repo": "UPDATE workspaces SET repo_identity='other/repo'",
                          "mode": "UPDATE import_jobs SET mode='since_last_sync'",
                          "checkpoint": "UPDATE import_jobs SET checkpoint_json='{}'"}
            session.execute(text(statements[change]))
        session.commit()
    # Snapshot only the job under test when a competitor exists.
    with Session(database) as session:
        before = session.scalar(select(ImportJob.checkpoint_json).where(ImportJob.job_id == "job"))
    with pytest.raises(ValueError):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    with Session(database) as session:
        assert session.scalars(select(ArtifactChunk)).all() == []
        assert session.scalar(select(ImportJob.checkpoint_json).where(ImportJob.job_id == "job")) == before


def test_changed_payload_or_stored_effects_fail_without_repair(database):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    prepared = prepare(sources[0])
    receipt = repo.publish_index(lease, source_key="source", batch=batch, prepared=prepared)
    values = prepared.records()
    values[0]["embedding"][0] += 1
    changed = replace(prepared, chunks_json=json.dumps(values))
    before = snapshot(database)
    with pytest.raises(PublicationConflict):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=changed)
    assert snapshot(database) == before
    with Session(database) as session:
        session.get(ArtifactChunk, receipt.chunk_ids[0]).embedding = [99.0, 1.0]
        session.commit()
    before = snapshot(database)
    with pytest.raises(PublicationConflict):
        repo.read_index_receipt("job", source_key="source", batch=batch, source=sources[0], config=config())
    assert snapshot(database) == before


@pytest.mark.parametrize("hidden", ["commit", "rollback", "late_failure"])
def test_repository_failure_preserves_old_chunks_and_checkpoint(database, monkeypatch, hidden):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    with Session(database) as session:
        ArtifactChunkRepository(session).replace_for_artifact(sources[0].artifact_id, [
            {"chunk_index": 0, "content": "Old", "embedding": [1, 2], "metadata_json": {}}
        ])
        session.commit()
    before = snapshot(database)
    original = ArtifactChunkRepository.replace_for_artifact
    def broken(repository, artifact_id, chunks):
        result = original(repository, artifact_id, chunks)
        if hidden == "late_failure":
            raise RuntimeError("Synthetic late failure")
        getattr(repository.session, hidden)()
        return result
    monkeypatch.setattr(ArtifactChunkRepository, "replace_for_artifact", broken)
    with pytest.raises(RuntimeError):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    assert snapshot(database) == before


@pytest.mark.parametrize("after_commit", [False, True])
def test_unknown_commit_can_be_read_after_invalidation_without_recomputation(database, after_commit):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    def factory():
        session = Session(database)
        def lose_ack(current):
            raise RuntimeError("Synthetic lost acknowledgement")
        event.listen(session, "after_commit" if after_commit else "before_commit", lose_ack)
        return session
    with pytest.raises(RuntimeError, match="lost acknowledgement"):
        publisher(database, factory=factory).publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()-interval '1 second'"))
    assert ImportLeaseRepository(lambda: Session(database), policy()).invalidate_expired("job")
    receipt = repo.read_index_receipt("job", source_key="source", batch=batch, source=sources[0], config=config())
    assert (receipt is not None) == after_commit
    assert snapshot(database)[0] == (3 if after_commit else 2)
    with pytest.raises(PublicationOwnershipLost):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))


def test_expiry_during_job_lock_wait_uses_fresh_database_time(database):
    lease, batch, repo, sources, _ = setup_index(database)
    before = snapshot(database)
    entered = Event()
    pids = []
    def trace(connection, cursor, statement, parameters, context, many):
        if "FOR UPDATE" in statement and "import_jobs" in statement:
            pids.append(connection.connection.driver_connection.info.backend_pid)
            entered.set()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.connect() as blocker:
            blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job' FOR UPDATE"))
            event.listen(database, "before_cursor_execute", trace)
            try:
                future = executor.submit(repo.publish_index, lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
                assert entered.wait(5)
                wait_for_lock(database, pids[0])
                blocker.execute(text("""UPDATE import_jobs SET lease_expires_at=(
                    SELECT query_start+(clock_timestamp()-query_start)/2 FROM pg_stat_activity WHERE pid=:pid
                ) WHERE job_id='job'"""), {"pid": pids[0]})
                blocker.commit()
                with pytest.raises(PublicationOwnershipLost):
                    future.result(timeout=10)
            finally:
                event.remove(database, "before_cursor_execute", trace)
    assert snapshot(database) == before


def test_admitted_index_is_atomic_across_expiry_and_reaper(database):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    before = snapshot(database)
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()+interval '2 seconds'"))
    admitted, release, reaper_entered = Event(), Event(), Event()
    pids = []
    def trace(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO artifact_chunks") and not admitted.is_set():
            admitted.set()
            assert release.wait(6)
        elif admitted.is_set() and "FOR UPDATE" in statement and "import_jobs" in statement:
            pids.append(connection.connection.driver_connection.info.backend_pid)
            reaper_entered.set()
    event.listen(database, "before_cursor_execute", trace)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            publication = executor.submit(repo.publish_index, lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
            try:
                assert admitted.wait(5)
                assert snapshot(database) == before
                invalidation = executor.submit(ImportLeaseRepository(lambda: Session(database), policy()).invalidate_expired, "job")
                assert reaper_entered.wait(5)
                wait_for_lock(database, pids[0])
                deadline = time.monotonic() + 4
                while True:
                    with database.connect() as observer:
                        if observer.scalar(text("SELECT clock_timestamp()>=lease_expires_at FROM import_jobs WHERE job_id='job'")):
                            break
                    assert time.monotonic() < deadline
                    Event().wait(0.01)
            finally:
                release.set()
            receipt = publication.result(timeout=10)
            assert invalidation.result(timeout=10)
    finally:
        release.set()
        event.remove(database, "before_cursor_execute", trace)
    assert repo.read_index_receipt("job", source_key="source", batch=batch, source=sources[0], config=config()) == receipt
    assert snapshot(database)[0] == 3 and snapshot(database)[1]["stage"] == "indexed"


@pytest.mark.parametrize("phase", ["chunk", "checkpoint", "lock"])
def test_timeouts_and_checkpoint_failure_rollback(database, phase):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    before = snapshot(database)
    def fail(connection, cursor, statement, parameters, context, many):
        if phase == "chunk" and statement.startswith("INSERT INTO artifact_chunks"):
            Event().wait(0.8)
        elif phase == "checkpoint" and statement.startswith("UPDATE import_jobs"):
            raise RuntimeError("Synthetic checkpoint failure")
    event.listen(database, "before_cursor_execute", fail)
    try:
        if phase == "lock":
            with database.connect() as blocker:
                blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job' FOR UPDATE"))
                with pytest.raises(Exception, match="lock timeout"):
                    publisher(database, lock_timeout_ms=100).publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
        else:
            with pytest.raises(Exception):
                publisher(database, lock_timeout_ms=100, statement_timeout_ms=200, transaction_timeout_ms=400).publish_index(
                    lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    finally:
        event.remove(database, "before_cursor_execute", fail)
    assert snapshot(database) == before


@pytest.mark.parametrize("limit", ["inventory", "content", "checkpoint"])
def test_inventory_and_checkpoint_budgets_fail_without_truncation(database, limit):
    lease, batch = seed(database, count=1)
    repo = publisher(database)
    repo.publish(lease, operation_key="source", batch=batch)
    with Session(database) as session:
        session.add(Artifact(workspace_id=batch.workspace_id, type="doc", source_id="history", repo="org/repo", content="x" * 2000))
        session.commit()
    before = snapshot(database)
    limits = {"inventory": {"max_artifacts": 1}, "content": {"max_payload_bytes": 1500},
              "checkpoint": {"max_checkpoint_bytes": 300}}[limit]
    with pytest.raises(PublicationConflict, match="budget"):
        publisher(database, limits=limits).begin(lease, source_key="source", batch=batch, config=config())
    assert snapshot(database) == before


def test_index_publication_preserves_reviewed_decision_and_source_reference(database):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    with Session(database) as session:
        decision = Decision(workspace_id=batch.workspace_id, title="Reviewed", problem="Problem",
                            chosen_option="Chosen", tradeoffs="Tradeoffs", review_state="accepted")
        session.add(decision)
        session.flush()
        reference = SourceRef(decision_id=decision.id, artifact_id=sources[0].artifact_id, quote="Human quote")
        session.add(reference)
        session.commit()
        decision_id, reference_id = decision.id, reference.id
    repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    with Session(database) as session:
        assert session.get(Decision, decision_id).review_state == "accepted"
        assert session.get(SourceRef, reference_id).quote == "Human quote"


def test_concurrent_distinct_units_preserve_each_other_and_source_receipt(database):
    lease, batch, repo, sources, source_receipt = setup_index(database)
    gate = Barrier(2, timeout=5)
    def invoke(source):
        result = prepare(source)
        gate.wait()
        return repo.publish_index(lease, source_key="source", batch=batch, prepared=result)
    with ThreadPoolExecutor(max_workers=2) as executor:
        receipts = list(executor.map(invoke, sources))
    assert sorted(receipt.checkpoint_version for receipt in receipts) == [3, 4]
    assert snapshot(database)[1]["stage"] == "indexed" and len(snapshot(database)[2]) == 2
    for source, receipt in zip(sources, receipts):
        assert repo.read_index_receipt("job", source_key="source", batch=batch, source=source, config=config()) == receipt
    assert repo.read_receipt("job", operation_key="source", batch=batch) == source_receipt


def test_source_and_inventory_are_required_before_index_effects(database):
    lease, batch = seed(database, count=1)
    repo = publisher(database)
    with pytest.raises(PublicationConflict, match="source publication"):
        repo.begin(lease, source_key="source", batch=batch, config=config())
    repo.publish(lease, operation_key="source", batch=batch)
    with Session(database) as session:
        row = session.scalar(select(Artifact))
        source = IndexSource(row.workspace_id, row.id, row.content)
    before = snapshot(database)
    assert repo.read_index_receipt("job", source_key="source", batch=batch, source=source, config=config()) is None
    with pytest.raises(PublicationConflict, match="inventory"):
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(source))
    assert snapshot(database) == before


@pytest.mark.parametrize("change", ["stage", "version", "manifest", "config", "receipt_version", "duplicate_id"])
def test_malformed_index_checkpoint_is_rejected_by_source_and_index_readers(database, change):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        checkpoint = dict(job.checkpoint_json)
        state = checkpoint["index_publication"]
        record = state["completed"][str(sources[0].artifact_id)]
        if change == "stage":
            checkpoint["stage"] = "indexing"
        elif change == "version":
            job.checkpoint_version += 1
        elif change == "manifest":
            state["manifest"][0]["content_hash"] = "0" * 64
        elif change == "config":
            del state["config"]["overlap_chars"]
            state["manifest_fingerprint"] = fingerprint({"manifest": state["manifest"], "config": state["config"]})
        elif change == "receipt_version":
            record["checkpoint_version"] = 99
        else:
            record["chunk_ids"] *= 2
        # Assign a fresh outer dictionary so SQLAlchemy tracks nested edits.
        session.execute(text("UPDATE import_jobs SET checkpoint_json=:checkpoint WHERE job_id='job'"),
                        {"checkpoint": json.dumps(checkpoint)})
        session.commit()
    before = snapshot(database)
    with pytest.raises(PublicationConflict):
        repo.read_receipt("job", operation_key="source", batch=batch)
    with pytest.raises(PublicationConflict):
        repo.read_index_receipt("job", source_key="source", batch=batch, source=sources[0], config=config())
    assert snapshot(database) == before


def test_index_requires_clean_session_and_samples_time_before_mutations(database):
    lease, batch, repo, sources, _ = setup_index(database, count=1)
    dirty = Session(database)
    dirty.begin()
    with pytest.raises(RuntimeError, match="fresh clean Session"):
        publisher(database, factory=lambda: dirty).publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    statements = []
    def trace(*args):
        statements.append(args[2])
    event.listen(database, "before_cursor_execute", trace)
    try:
        repo.publish_index(lease, source_key="source", batch=batch, prepared=prepare(sources[0]))
    finally:
        event.remove(database, "before_cursor_execute", trace)
    lock = next(i for i, sql in enumerate(statements) if "FOR UPDATE" in sql and "import_jobs" in sql)
    assert statements[lock + 1].strip().startswith("SELECT clock_timestamp()")
    assert all(not sql.startswith(("DELETE FROM artifact_chunks", "INSERT INTO artifact_chunks", "UPDATE import_jobs"))
               for sql in statements[:lock + 2])
