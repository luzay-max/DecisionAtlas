"""Fenced source effects on a fresh isolated PostgreSQL database, never app data."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from datetime import UTC, datetime
import os
from threading import Barrier, Event
import time

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session

from app.db.models import Artifact, Decision, ImportHistoryQuarantine, ImportJob, SourceRef, Workspace
from app.ingest.github_importer import GitHubImporter
from app.ingest.github_types import GitHubArtifactPayload, GitHubImportResult
from app.ingest.prepared_import import PreparedArtifact, PreparedImport, canonical_json
from app.repositories.artifacts import ArtifactRepository
from app.repositories.import_leases import ImportLeaseRepository, LeasePolicy
from app.repositories.import_publication import ImportArtifactPublisher, PublicationConflict, PublicationOwnershipLost


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("DECISIONATLAS_PUBLICATION_PG17_CI_URL", "")
    if not url:
        pytest.skip("Publication tests require a fresh dedicated synthetic PostgreSQL database")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("Publication tests require explicit PostgreSQL psycopg")
    engine = create_engine(url, isolation_level="REPEATABLE READ")
    with engine.connect() as connection:
        upper = 190000 if os.getenv("DECISIONATLAS_PUBLICATION_ALLOW_PG18_COMPAT") == "1" else 180000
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


def policy(**changes):
    return LeasePolicy(**(dict(lease_seconds=60, lock_timeout_ms=3000,
                              statement_timeout_ms=5000, transaction_timeout_ms=8000) | changes))


def publisher(engine, *, factory=None, **changes):
    return ImportArtifactPublisher(factory or (lambda: Session(engine)), policy(**changes),
                                   max_artifacts=20, max_payload_bytes=100_000)


def seed(engine, *, count=2):
    with Session(engine) as session:
        workspace = Workspace(slug="synthetic-publication", name="Synthetic publication",
                              owner_scope="owner", repo_identity="org/repo", repo_url="https://github.com/org/repo")
        session.add(workspace)
        session.flush()
        workspace_id = workspace.id
        session.add(ImportJob(job_id="job", workspace_id=workspace_id, repo="org/repo", protocol_version="b07-v1"))
        session.commit()
    artifacts = tuple(PreparedArtifact.from_payload(GitHubArtifactPayload(
        "doc", f"docs/{i}.md", "org/repo", f"Synthetic {i}", f"Evidence {i}", None, None,
        datetime(2026, 1, 1, tzinfo=UTC), {"synthetic": i},
    )) for i in range(count))
    result = GitHubImportResult(count, {"issue": 0, "pr": 0, "commit": 0, "doc": count}, count, count, {}, {"general": count})
    prepared = PreparedImport(workspace_id, "owner", "org/repo", "full", None, artifacts, canonical_json(asdict(result)))
    lease = ImportLeaseRepository(lambda: Session(engine), policy()).claim(worker_id="worker")
    assert lease is not None
    return lease, prepared


def assert_unpublished(engine):
    with Session(engine) as session:
        assert session.scalars(select(Artifact)).all() == []
        job = session.scalar(select(ImportJob).where(ImportJob.job_id == "job"))
        assert job.checkpoint_json is None and job.checkpoint_version == job.imported_count == 0


def wait_for_lock(engine, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with engine.connect() as connection:
            if connection.scalar(text("SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=:pid"), {"pid": pid}):
                return
        Event().wait(0.01)
    pytest.fail("Expected PostgreSQL row lock wait was not observed")


@pytest.mark.parametrize("count", [0, 2])
def test_batch_and_checkpoint_are_visible_together_and_receipt_is_immutable(database, count):
    lease, prepared = seed(database, count=count)
    repo = publisher(database)
    statements = []
    event.listen(database, "before_cursor_execute", lambda *args: statements.append(args[2]))
    receipt = repo.publish(lease, operation_key="source-v1", batch=prepared)
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert job.checkpoint_version == 1 and job.imported_count == count and job.status == "running"
        assert job.checkpoint_json["artifact_publication"]["artifact_ids"] == list(receipt.artifact_ids)
        assert len(session.scalars(select(Artifact)).all()) == count
    lock_index = next(i for i, sql in enumerate(statements) if "FOR UPDATE" in sql and "import_jobs" in sql)
    assert statements[lock_index + 1].strip().startswith("SELECT clock_timestamp()")
    assert all(not sql.lstrip().startswith(("INSERT INTO artifacts", "UPDATE artifacts")) for sql in statements[:lock_index + 2])
    assert repo.publish(lease, operation_key="source-v1", batch=prepared) == receipt
    assert repo.read_receipt("job", operation_key="source-v1", batch=prepared) == receipt


def test_concurrent_exact_duplicates_publish_once(database):
    lease, prepared = seed(database)
    gate = Barrier(2, timeout=5)
    def invoke():
        gate.wait()
        return publisher(database).publish(lease, operation_key="source", batch=prepared)
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(lambda _: invoke(), range(2)))
    assert results[0] == results[1]
    with Session(database) as session:
        assert len(session.scalars(select(Artifact)).all()) == 2
        assert session.scalar(select(ImportJob.checkpoint_version)) == 1


@pytest.mark.parametrize("change", ["key", "content", "capture", "summary"])
def test_conflicting_request_preserves_committed_effects(database, change):
    lease, prepared = seed(database)
    repo = publisher(database)
    receipt = repo.publish(lease, operation_key="source", batch=prepared)
    changed = prepared
    if change in ("content", "capture"):
        values = {"content": "Changed"} if change == "content" else {"metadata_json": '{"new_capture":true}'}
        changed = replace(prepared, artifacts=(replace(prepared.artifacts[0], **values), *prepared.artifacts[1:]))
    elif change == "summary":
        result = prepared.result()
        result.skipped_document_counts["other"] = 1
        changed = replace(prepared, result_json=canonical_json(asdict(result)))
    with pytest.raises(PublicationConflict):
        repo.publish(lease, operation_key="other" if change == "key" else "source", batch=changed)
    assert repo.read_receipt("job", operation_key="source", batch=prepared) == receipt


@pytest.mark.parametrize("change", ["expired", "generation", "token", "worker", "pause", "terminal", "legacy"])
def test_stale_or_ineligible_owner_writes_nothing(database, change):
    lease, prepared = seed(database)
    changes = {
        "expired": "lease_expires_at=clock_timestamp()-interval '1 second'",
        "generation": "lease_generation=lease_generation+1", "token": "lease_token='replacement'",
        "worker": "worker_id='replacement'", "pause": "status='pause_requested',pause_requested_at=clock_timestamp()",
        "terminal": "status='succeeded'", "legacy": "protocol_version='legacy'",
    }
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET " + changes[change]))
    with pytest.raises((PublicationOwnershipLost, PublicationConflict)):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    assert_unpublished(database)


def test_quarantine_and_unresolved_competing_job_block_publication(database):
    lease, prepared = seed(database)
    with Session(database) as session:
        session.add(ImportHistoryQuarantine(owner_scope="owner", scope_kind="repository",
                    canonical_repo_key="org/repo", reason_code="synthetic_history"))
        session.commit()
    with pytest.raises(ValueError, match="quarantined"):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    assert_unpublished(database)
    with database.begin() as connection:
        connection.execute(text("DELETE FROM import_history_quarantines"))
    with Session(database) as session:
        session.add(ImportJob(job_id="competing", workspace_id=prepared.workspace_id, repo="org/repo", status="manual_intervention"))
        session.commit()
    with pytest.raises(PublicationConflict, match="unresolved"):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    assert_unpublished(database)


@pytest.mark.parametrize("source", [None, "", " ", "\t", " padded ", "duplicate"])
def test_ambiguous_history_is_not_repaired(database, source):
    lease, prepared = seed(database)
    with Session(database) as session:
        for _ in range(2 if source == "duplicate" else 1):
            session.add(Artifact(workspace_id=prepared.workspace_id, type="doc", source_id=source,
                                 repo="org/repo", content="Historical evidence"))
        session.commit()
    with pytest.raises(PublicationConflict, match="Historical"):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    with Session(database) as session:
        assert all(row.content == "Historical evidence" for row in session.scalars(select(Artifact)))
        assert session.scalar(select(ImportJob.checkpoint_version)) == 0


def test_failure_on_later_row_rolls_back_prior_update_and_insert(database):
    lease, prepared = seed(database, count=3)
    with Session(database) as session:
        session.add(Artifact(workspace_id=prepared.workspace_id, type="doc", source_id="docs/0.md",
                             repo="org/repo", content="Old revision"))
        session.commit()
    def fail(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO artifacts") and parameters.get("source_id") == "docs/2.md":
            raise RuntimeError("Synthetic late source failure")
    event.listen(database, "before_cursor_execute", fail)
    try:
        with pytest.raises(RuntimeError, match="late source"):
            publisher(database).publish(lease, operation_key="source", batch=prepared)
    finally:
        event.remove(database, "before_cursor_execute", fail)
    with Session(database) as session:
        rows = session.scalars(select(Artifact)).all()
        assert len(rows) == 1 and rows[0].content == "Old revision"
        assert session.scalar(select(ImportJob.checkpoint_version)) == 0


@pytest.mark.parametrize("hidden", ["commit", "rollback"])
def test_source_repository_cannot_end_the_owned_transaction(database, monkeypatch, hidden):
    lease, prepared = seed(database)
    original = ArtifactRepository.upsert
    def broken(repository, **values):
        artifact = original(repository, **values)
        getattr(repository.session, hidden)()
        return artifact
    monkeypatch.setattr(ArtifactRepository, "upsert", broken)
    with pytest.raises(RuntimeError, match="must not"):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    assert_unpublished(database)


def test_lease_crosses_expiry_during_lock_wait_without_source_writes(database):
    lease, prepared = seed(database)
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
                future = executor.submit(publisher(database).publish, lease, operation_key="source", batch=prepared)
                assert entered.wait(5)
                wait_for_lock(database, pids[0])
                blocker.execute(text("""UPDATE import_jobs SET lease_expires_at=(
                    SELECT query_start+(clock_timestamp()-query_start)/2 FROM pg_stat_activity WHERE pid=:pid
                ) WHERE job_id='job'"""), {"pid": pids[0]})
                assert blocker.scalar(text("""SELECT a.query_start < j.lease_expires_at AND j.lease_expires_at < clock_timestamp()
                    FROM pg_stat_activity a CROSS JOIN import_jobs j WHERE a.pid=:pid AND j.job_id='job'"""), {"pid": pids[0]})
                blocker.commit()
                with pytest.raises(PublicationOwnershipLost):
                    future.result(timeout=10)
            finally:
                event.remove(database, "before_cursor_execute", trace)
    assert_unpublished(database)


@pytest.mark.parametrize("after_commit", [False, True])
def test_unknown_commit_is_read_back_without_replay(database, after_commit):
    lease, prepared = seed(database)
    def factory():
        session = Session(database)
        def lose_ack(current):
            raise RuntimeError("Synthetic lost commit acknowledgement")
        event.listen(session, "after_commit" if after_commit else "before_commit", lose_ack)
        return session
    with pytest.raises(RuntimeError, match="lost commit acknowledgement"):
        publisher(database, factory=factory).publish(lease, operation_key="source", batch=prepared)
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()-interval '1 second'"))
    repo = publisher(database)
    receipt = repo.read_receipt("job", operation_key="source", batch=prepared)
    assert (receipt is not None) == after_commit
    with pytest.raises(PublicationOwnershipLost):
        repo.publish(lease, operation_key="source", batch=prepared)
    with Session(database) as session:
        assert len(session.scalars(select(Artifact)).all()) == (2 if after_commit else 0)


def test_changed_effects_fail_receipt_readback_without_repair(database):
    lease, prepared = seed(database)
    repo = publisher(database)
    repo.publish(lease, operation_key="source", batch=prepared)
    with database.begin() as connection:
        connection.execute(text("UPDATE artifacts SET content='Externally changed'"))
    with pytest.raises(PublicationConflict, match="no longer prove"):
        repo.read_receipt("job", operation_key="source", batch=prepared)


def test_oversized_transaction_times_out_and_rolls_back_source_and_checkpoint(database):
    lease, prepared = seed(database)
    def stall(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO artifacts"):
            Event().wait(0.8)
    event.listen(database, "before_cursor_execute", stall)
    try:
        with pytest.raises(Exception) as error:
            publisher(database, lock_timeout_ms=100, statement_timeout_ms=200,
                      transaction_timeout_ms=400).publish(lease, operation_key="source", batch=prepared)
        assert "timeout" in str(error.value).lower() or "closed" in str(error.value).lower()
    finally:
        event.remove(database, "before_cursor_execute", stall)
    assert_unpublished(database)


def test_publication_lock_timeout_leaves_effects_absent(database):
    lease, prepared = seed(database)
    with database.connect() as blocker:
        blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job' FOR UPDATE"))
        with pytest.raises(Exception) as error:
            publisher(database, lock_timeout_ms=100).publish(lease, operation_key="source", batch=prepared)
        assert "lock timeout" in str(error.value).lower()
    assert_unpublished(database)


def test_admitted_unit_can_finish_after_expiry_and_reaper_preserves_checkpoint(database):
    lease, prepared = seed(database)
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()+interval '2 seconds'"))
    admitted, release, reaper_entered = Event(), Event(), Event()
    pids = []
    def trace(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO artifacts") and not admitted.is_set():
            assert connection.scalar(text("SELECT clock_timestamp()<lease_expires_at FROM import_jobs WHERE job_id='job'"))
            admitted.set()
            assert release.wait(6), "Release admitted publication before its transaction budget"
        elif admitted.is_set() and "FOR UPDATE" in statement and "import_jobs" in statement:
            pids.append(connection.connection.driver_connection.info.backend_pid)
            reaper_entered.set()
    event.listen(database, "before_cursor_execute", trace)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            publication = executor.submit(publisher(database).publish, lease, operation_key="source", batch=prepared)
            try:
                assert admitted.wait(5)
                # Uncommitted rows and checkpoint are invisible from an observer.
                assert_unpublished(database)
                invalidation = executor.submit(ImportLeaseRepository(lambda: Session(database), policy()).invalidate_expired, "job")
                assert reaper_entered.wait(5)
                wait_for_lock(database, pids[0])
                deadline = time.monotonic() + 4
                while True:
                    with database.connect() as observer:
                        expired = observer.scalar(text("SELECT clock_timestamp()>=lease_expires_at FROM import_jobs WHERE job_id='job'"))
                    if expired:
                        break
                    assert time.monotonic() < deadline
                    Event().wait(0.01)
            finally:
                release.set()
            receipt = publication.result(timeout=10)
            assert invalidation.result(timeout=10) is True
    finally:
        release.set()
        event.remove(database, "before_cursor_execute", trace)
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert job.status == "manual_intervention" and job.lease_generation == lease.generation + 1
        assert job.checkpoint_version == 1 and job.imported_count == 2
    assert publisher(database).read_receipt("job", operation_key="source", batch=prepared) == receipt
    with pytest.raises(PublicationOwnershipLost):
        publisher(database).publish(lease, operation_key="source", batch=prepared)


def test_heartbeat_waits_for_bounded_publication_and_renews_after_commit(database):
    lease, prepared = seed(database)
    admitted, release, heartbeat_entered = Event(), Event(), Event()
    pids = []
    def trace(connection, cursor, statement, parameters, context, many):
        if statement.startswith("INSERT INTO artifacts") and not admitted.is_set():
            admitted.set()
            assert release.wait(6)
        elif admitted.is_set() and "FOR UPDATE" in statement and "import_jobs" in statement:
            pids.append(connection.connection.driver_connection.info.backend_pid)
            heartbeat_entered.set()
    event.listen(database, "before_cursor_execute", trace)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            publication = executor.submit(publisher(database).publish, lease, operation_key="source", batch=prepared)
            try:
                assert admitted.wait(5)
                heartbeat = executor.submit(ImportLeaseRepository(lambda: Session(database), policy()).heartbeat, lease)
                assert heartbeat_entered.wait(5)
                wait_for_lock(database, pids[0])
            finally:
                release.set()
            assert publication.result(timeout=10) is not None
            renewed = heartbeat.result(timeout=10)
            assert renewed is not None and renewed.expires_at > lease.expires_at
    finally:
        release.set()
        event.remove(database, "before_cursor_execute", trace)


def test_prepared_importer_output_publishes_after_preparation_session_closes(database):
    lease, _ = seed(database, count=0)
    class SyntheticClient:
        def fetch_issues(self, repo, **kwargs):
            return [GitHubArtifactPayload("issue", "1", repo, "Issue", "Evidence", None, None, None, {})]
        def fetch_pull_requests(self, repo, **kwargs):
            return []
        def fetch_commits(self, repo, **kwargs):
            return []
        def get_default_branch(self, repo):
            return "main"
        def list_repository_files(self, repo, **kwargs):
            return []
    with Session(database) as session:
        prepared = GitHubImporter(session, SyntheticClient()).prepare_repo(workspace_slug="synthetic-publication", repo="org/repo")
        assert session.scalars(select(Artifact)).all() == []
    repo = publisher(database)
    receipt = repo.publish(lease, operation_key="source", batch=prepared)
    assert len(receipt.artifact_ids) == 1
    assert repo.read_receipt("job", operation_key="source", batch=prepared) == receipt


def test_source_update_preserves_reviewed_decision_and_human_reference(database):
    lease, prepared = seed(database)
    with Session(database) as session:
        artifact = Artifact(workspace_id=prepared.workspace_id, type="doc", source_id="docs/0.md",
                            repo="org/repo", content="Reviewed historical quote")
        decision = Decision(workspace_id=prepared.workspace_id, title="Reviewed", problem="Problem",
                            chosen_option="Chosen", tradeoffs="Tradeoffs", review_state="accepted")
        session.add_all([artifact, decision])
        session.flush()
        reference = SourceRef(decision_id=decision.id, artifact_id=artifact.id, quote="Reviewed historical quote")
        session.add(reference)
        session.commit()
        decision_id, reference_id, artifact_id = decision.id, reference.id, artifact.id
    receipt = publisher(database).publish(lease, operation_key="source", batch=prepared)
    assert artifact_id in receipt.artifact_ids
    with Session(database) as session:
        assert session.get(Decision, decision_id).review_state == "accepted"
        reference = session.get(SourceRef, reference_id)
        assert reference.quote == "Reviewed historical quote" and reference.artifact_id == artifact_id


@pytest.mark.parametrize("change", ["owner", "repo", "mode", "checkpoint"])
def test_target_changes_and_unknown_checkpoints_fail_without_source_writes(database, change):
    lease, prepared = seed(database)
    statements = {
        "owner": "UPDATE workspaces SET owner_scope='different'",
        "repo": "UPDATE workspaces SET repo_identity='different/repo'",
        "mode": "UPDATE import_jobs SET mode='since_last_sync'",
        "checkpoint": "UPDATE import_jobs SET checkpoint_version=2,checkpoint_json='{}'",
    }
    with database.begin() as connection:
        connection.execute(text(statements[change]))
    with pytest.raises(ValueError):
        publisher(database).publish(lease, operation_key="source", batch=prepared)
    with Session(database) as session:
        assert session.scalars(select(Artifact)).all() == []
