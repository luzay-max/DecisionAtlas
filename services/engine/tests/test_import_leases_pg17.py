"""Isolated synthetic PostgreSQL 17 only; no providers or live job conversion."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import os
from threading import Barrier, Event
import time

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session

from app.db.models import ImportHistoryQuarantine, ImportJob, Workspace
from app.repositories.import_admission import lock_owner_admission
from app.repositories.import_leases import ImportLeaseRepository, LeasePolicy


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("DECISIONATLAS_LEASE_PG17_CI_URL", "")
    if not url:
        pytest.skip("Lease PostgreSQL tests require a fresh dedicated synthetic CI database")
    if not url.startswith("postgresql+psycopg://"):
        pytest.fail("Lease test database must explicitly use PostgreSQL psycopg")
    engine = create_engine(url, isolation_level="REPEATABLE READ")
    with engine.connect() as connection:
        version = int(connection.scalar(text("SHOW server_version_num")))
        # Explicit opt-in permits supplemental local PG18 evidence only. CI is PG17.
        upper = 190000 if os.getenv("DECISIONATLAS_LEASE_ALLOW_PG18_COMPAT") == "1" else 180000
        assert 170000 <= version < upper
        assert not inspect(connection).get_table_names(), "Refuse existing tables in lease test database"
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("DATABASE_URL", url)
        command.upgrade(Config("alembic.ini"), "head")
    yield engine
    engine.dispose()


@pytest.fixture
def database(pg_engine):
    # Only after the module fixture proved this is an empty dedicated database.
    with pg_engine.begin() as connection:
        connection.execute(text("DELETE FROM import_history_quarantines"))
        connection.execute(text("DELETE FROM import_jobs"))
        connection.execute(text("DELETE FROM workspaces"))
    return pg_engine


def repository(engine, **overrides):
    values = dict(lease_seconds=60, lock_timeout_ms=3000,
                  statement_timeout_ms=5000, transaction_timeout_ms=8000)
    return ImportLeaseRepository(lambda: Session(engine), LeasePolicy(**(values | overrides)))


def seed(engine, suffix="one", *, workspace_id=None, **changes):
    with Session(engine) as session:
        if workspace_id is None:
            workspace = Workspace(slug=f"synthetic-{suffix}", name="Synthetic lease test",
                                  owner_scope=f"owner-{suffix}", repo_identity=f"org/{suffix}",
                                  repo_url=f"https://github.com/org/{suffix}")
            session.add(workspace)
            session.flush()
            workspace_id = workspace.id
        job = ImportJob(job_id=f"job-{suffix}", workspace_id=workspace_id, repo=f"org/{suffix}",
                        protocol_version="b07-v1", status="queued")
        for key, value in changes.items():
            if key in ("started_at", "finished_at") and isinstance(value, datetime):
                value = value.astimezone(UTC).replace(tzinfo=None)
            setattr(job, key, value)
        session.add(job)
        session.commit()
        return workspace_id


def expire(engine, job_id="job-one"):
    with engine.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE job_id=:job"), {"job": job_id})


def test_two_workers_claim_exactly_once_and_snapshot_only_after_commit(database):
    seed(database)
    gate = Barrier(2, timeout=10)
    def invoke(worker):
        gate.wait()
        return repository(database).claim(worker_id=worker)
    with ThreadPoolExecutor(max_workers=2) as executor:
        leases = list(executor.map(invoke, ["worker-a", "worker-b"]))
    winner = [lease for lease in leases if lease is not None]
    assert len(winner) == 1
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert (job.status, job.attempt_count, job.lease_generation) == ("running", 1, 1)
        assert (job.worker_id, job.lease_token) == (winner[0].worker_id, winner[0].token)
        assert job.started_at == job.heartbeat_at.astimezone(UTC).replace(tzinfo=None)


def test_different_workspaces_can_claim_while_other_job_row_is_locked(database):
    seed(database)
    seed(database, "two")
    with database.connect() as blocker:
        blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job-one' FOR UPDATE"))
        lease = repository(database).claim(worker_id="other")
        assert lease.job_id == "job-two"


@pytest.mark.parametrize("changes", [
    {"protocol_version": "legacy"}, {"status": "paused"}, {"status": "succeeded"},
    {"status": "retry_wait"}, {"attempt_count": 1}, {"lease_generation": 2},
    {"started_at": datetime.now(UTC)}, {"checkpoint_json": {}},
    {"available_at": datetime.now(UTC) + timedelta(days=1)},
])
def test_legacy_executed_paused_terminal_or_not_due_is_untouched(database, changes):
    seed(database, **changes)
    assert repository(database).claim(worker_id="worker") is None
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        for key, value in changes.items():
            actual = getattr(job, key)
            if isinstance(value, datetime):
                actual = actual.replace(tzinfo=UTC) if actual.tzinfo is None else actual
            assert actual == value


@pytest.mark.parametrize("scope", ["owner_scope", "repository"])
def test_quarantine_canonical_identity_blocks_claim(database, scope):
    seed(database, repo="https://github.com/ORG/ONE.git")
    with Session(database) as session:
        session.add(ImportHistoryQuarantine(owner_scope="owner-one", scope_kind=scope,
                    canonical_repo_key="org/one" if scope == "repository" else None,
                    reason_code="synthetic_history"))
        session.commit()
    assert repository(database).claim(worker_id="worker") is None


def test_duplicate_workspace_active_jobs_block_claim(database):
    workspace = seed(database)
    seed(database, "two", workspace_id=workspace, repo="org/one")
    assert repository(database).claim(worker_id="worker") is None


def test_workspace_identity_change_blocks_claim(database):
    seed(database)
    with database.begin() as connection:
        connection.execute(text("UPDATE workspaces SET repo_identity='other/repo'"))
    assert repository(database).claim(worker_id="worker") is None


def test_owner_lock_wait_rereads_quarantine_under_read_committed(database):
    seed(database)
    waiting = Event()
    def trace(connection, cursor, statement, parameters, context, many):
        if "pg_advisory_xact_lock" in statement:
            waiting.set()
    event.listen(database, "before_cursor_execute", trace)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            with Session(database) as blocker:
                lock_owner_admission(blocker, "owner-one")
                # The blocker triggered the listener too; wait for the claimant separately.
                waiting.clear()
                future = executor.submit(repository(database).claim, worker_id="worker")
                assert waiting.wait(5)
                blocker.add(ImportHistoryQuarantine(owner_scope="owner-one", scope_kind="owner_scope",
                            reason_code="synthetic_concurrent_history"))
                blocker.commit()
            assert future.result(timeout=10) is None
    finally:
        event.remove(database, "before_cursor_execute", trace)


def test_heartbeat_and_invalidation_check_identity_preserve_pause_and_checkpoint(database):
    seed(database)
    repo = repository(database)
    lease = repo.claim(worker_id="worker")
    for stale in (replace(lease, generation=0), replace(lease, token="wrong"), replace(lease, worker_id="wrong")):
        assert repo.heartbeat(stale) is None
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET status='pause_requested', pause_requested_at=clock_timestamp(), checkpoint_version=1, checkpoint_json='{}'"))
    renewed = repo.heartbeat(lease)
    assert renewed.expires_at > lease.expires_at
    assert repo.invalidate_expired(lease.job_id) is False
    expire(database)
    assert repo.heartbeat(lease) is None
    assert repo.invalidate_expired(lease.job_id) is True
    assert repo.invalidate_expired(lease.job_id) is False
    assert repo.heartbeat(renewed) is None
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert (job.status, job.lease_generation, job.attempt_count) == ("manual_intervention", 2, 1)
        assert job.checkpoint_json == {} and job.pause_requested_at is not None
        assert job.worker_id is job.lease_token is job.lease_expires_at is None


def wait_for_pg_lock(engine, pid):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with engine.connect() as observer:
            waiting = observer.scalar(text("SELECT wait_event_type='Lock' FROM pg_stat_activity WHERE pid=:pid"), {"pid": pid})
            if waiting:
                return
        # Polling observes an actual PG lock wait; delay alone is not the race proof.
        Event().wait(0.01)
    pytest.fail("PostgreSQL caller did not reach the expected row-lock wait")


def test_heartbeat_waiting_before_expiry_rejects_after_expiry_and_clock_is_separate(database):
    seed(database)
    repo = repository(database)
    lease = repo.claim(worker_id="worker")
    caller_pid = []
    entered = Event()
    statements = []
    def trace(connection, cursor, statement, parameters, context, many):
        if "FOR UPDATE" in statement and "import_jobs" in statement:
            caller_pid.append(connection.connection.driver_connection.info.backend_pid)
            entered.set()
        statements.append((connection.connection.driver_connection.info.backend_pid, statement))
    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.connect() as blocker:
            blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job-one' FOR UPDATE"))
            event.listen(database, "before_cursor_execute", trace)
            try:
                future = executor.submit(repo.heartbeat, lease)
                assert entered.wait(5)
                wait_for_pg_lock(database, caller_pid[0])
                # Expiry was live when the waiting statement began, then crossed while locked.
                blocker.execute(text("""
                    UPDATE import_jobs SET lease_expires_at=(
                        SELECT query_start + (clock_timestamp()-query_start)/2
                        FROM pg_stat_activity WHERE pid=:pid
                    ) WHERE job_id='job-one'
                """), {"pid": caller_pid[0]})
                # A stale statement timestamp would authorize renewal here.
                assert blocker.scalar(text("""
                    SELECT a.query_start < j.lease_expires_at
                        AND j.lease_expires_at < clock_timestamp()
                    FROM pg_stat_activity a CROSS JOIN import_jobs j
                    WHERE a.pid=:pid AND j.job_id='job-one'
                """), {"pid": caller_pid[0]})
                blocker.commit()
                assert future.result(timeout=10) is None
            finally:
                event.remove(database, "before_cursor_execute", trace)
    caller_statements = [sql for pid, sql in statements if pid == caller_pid[0]]
    lock_index = next(i for i, sql in enumerate(caller_statements) if "FOR UPDATE" in sql)
    assert "clock_timestamp()" not in caller_statements[lock_index]
    assert caller_statements[lock_index + 1].strip().startswith("SELECT clock_timestamp()")


def test_invalidator_waits_for_renewal_and_rereads_committed_expiry(database):
    seed(database)
    repo = repository(database)
    lease = repo.claim(worker_id="worker")
    entered = Event()
    caller_pid = []
    def trace(connection, cursor, statement, parameters, context, many):
        if "FOR UPDATE" in statement and "import_jobs" in statement:
            caller_pid.append(connection.connection.driver_connection.info.backend_pid)
            entered.set()
    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.connect() as blocker:
            blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job-one' FOR UPDATE"))
            event.listen(database, "before_cursor_execute", trace)
            try:
                future = executor.submit(repo.invalidate_expired, lease.job_id)
                assert entered.wait(5)
                wait_for_pg_lock(database, caller_pid[0])
                blocker.execute(text("UPDATE import_jobs SET lease_expires_at=clock_timestamp()+interval '60 seconds' WHERE job_id='job-one'"))
                blocker.commit()
                assert future.result(timeout=10) is False
            finally:
                event.remove(database, "before_cursor_execute", trace)


def test_transaction_timeout_rolls_back_stalled_claim_without_issuing_lease(database):
    seed(database)
    repo = repository(database, lock_timeout_ms=100, statement_timeout_ms=200, transaction_timeout_ms=400)
    def stall(connection, cursor, statement, parameters, context, many):
        if "UPDATE import_jobs" in statement:
            Event().wait(0.8)
    event.listen(database, "before_cursor_execute", stall)
    try:
        with pytest.raises(Exception) as error:
            repo.claim(worker_id="worker")
        assert "timeout" in str(error.value).lower() or "closed" in str(error.value).lower()
    finally:
        event.remove(database, "before_cursor_execute", stall)
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert (job.status, job.attempt_count, job.lease_generation) == ("queued", 0, 0)


def test_unknown_commit_does_not_return_a_lease_or_replay_persisted_claim(database):
    seed(database)
    def factory():
        session = Session(database)
        event.listen(session, "after_flush", lambda current, context: current.info.update(mutated=True))
        def unknown(current):
            if current.info.get("mutated"):
                raise RuntimeError("Synthetic lost commit acknowledgement")
        event.listen(session, "after_commit", unknown)
        return session
    repo = repository(database)
    uncertain = ImportLeaseRepository(factory, repo._policy)
    with pytest.raises(RuntimeError, match="lost commit acknowledgement"):
        uncertain.claim(worker_id="worker")
    assert repo.claim(worker_id="second-worker") is None
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert (job.status, job.attempt_count, job.lease_generation) == ("running", 1, 1)


def test_generation_changes_block_returning_worker_even_with_same_token(database):
    seed(database)
    repo = repository(database)
    lease = repo.claim(worker_id="worker")
    with database.begin() as connection:
        connection.execute(text("UPDATE import_jobs SET lease_generation=lease_generation+1"))
    assert repo.heartbeat(lease) is None


def test_competing_claims_for_distinct_workspaces_both_commit(database):
    seed(database)
    seed(database, "two")
    gate = Barrier(2, timeout=10)
    def invoke(worker):
        gate.wait()
        return repository(database).claim(worker_id=worker)
    with ThreadPoolExecutor(max_workers=2) as executor:
        leases = list(executor.map(invoke, ["worker-a", "worker-b"]))
    assert {lease.job_id for lease in leases} == {"job-one", "job-two"}


def test_row_lock_timeout_leaves_heartbeat_unchanged(database):
    seed(database)
    repo = repository(database, lock_timeout_ms=100)
    lease = repo.claim(worker_id="worker")
    with database.connect() as blocker:
        blocker.execute(text("SELECT id FROM import_jobs WHERE job_id='job-one' FOR UPDATE"))
        with pytest.raises(Exception) as error:
            repo.heartbeat(lease)
        assert "lock timeout" in str(error.value).lower()
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        assert job.lease_expires_at == lease.expires_at
