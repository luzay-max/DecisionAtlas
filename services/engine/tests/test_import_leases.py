"""Local contract checks; SQLite must never stand in for PostgreSQL locking."""
from datetime import UTC, datetime, timedelta
from dataclasses import FrozenInstanceError

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.models import ImportJob, Workspace
from app.repositories.import_leases import ImportLeaseRepository, Lease, LeasePolicy


def policy(**overrides):
    values = dict(lease_seconds=30, lock_timeout_ms=1000,
                  statement_timeout_ms=2000, transaction_timeout_ms=4000)
    return LeasePolicy(**(values | overrides))


@pytest.mark.parametrize("field", ["lease_seconds", "lock_timeout_ms", "statement_timeout_ms", "transaction_timeout_ms"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, "10", None])
def test_policy_requires_explicit_positive_integer_budgets(field, value):
    with pytest.raises(ValueError):
        policy(**{field: value})


def test_policy_rejects_timeout_order_that_disables_the_transaction_bound():
    with pytest.raises(ValueError):
        policy(lock_timeout_ms=3000)
    with pytest.raises(ValueError):
        policy(statement_timeout_ms=5000)
    with pytest.raises(ValueError):
        policy(lease_seconds=1)


def test_lease_is_immutable_and_does_not_expose_token_in_repr():
    lease = Lease("synthetic-job", "worker-a", "private-opaque-token", 1,
                  datetime.now(UTC) + timedelta(seconds=30))
    assert "private-opaque-token" not in repr(lease)
    with pytest.raises(FrozenInstanceError):
        lease.generation = 2


@pytest.mark.parametrize("operation", ["claim", "heartbeat", "invalidate_expired"])
def test_sqlite_is_rejected_before_executing_sql(operation):
    engine = create_engine("sqlite://")
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    repository = ImportLeaseRepository(lambda: Session(engine), policy())
    lease = Lease("job", "worker", "token", 1, datetime.now(UTC))
    with pytest.raises(RuntimeError, match="PostgreSQL 17"):
        if operation == "claim":
            repository.claim(worker_id="worker")
        elif operation == "heartbeat":
            repository.heartbeat(lease)
        else:
            repository.invalidate_expired("job")
    assert statements == []
    engine.dispose()


@pytest.mark.parametrize("kind", ["pending", "transaction", "identity"])
def test_dirty_factory_session_is_rejected_without_autoflush(kind):
    engine = create_engine("sqlite://")
    Workspace.__table__.create(engine)
    session = Session(engine, expire_on_commit=False)
    workspace = Workspace(slug="synthetic", name="Synthetic")
    if kind == "pending":
        session.add(workspace)
    elif kind == "transaction":
        session.begin()
    else:
        session.add(workspace)
        session.commit()
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    with pytest.raises(RuntimeError, match="fresh.*Session"):
        ImportLeaseRepository(lambda: session, policy()).claim(worker_id="worker")
    assert statements == []
    engine.dispose()


@pytest.mark.parametrize("worker", ["", "   ", " worker ", "x" * 129, None])
def test_invalid_worker_is_rejected_before_opening_session(worker):
    def forbidden():
        pytest.fail("invalid input must not start a transaction")
    with pytest.raises(ValueError):
        ImportLeaseRepository(forbidden, policy()).claim(worker_id=worker)


@pytest.mark.parametrize("limit", [0, -1, 101, True, 1.5])
def test_candidate_window_is_bounded(limit):
    with pytest.raises(ValueError):
        ImportLeaseRepository(lambda: pytest.fail("unexpected Session"), policy()).claim(
            worker_id="worker", candidate_limit=limit,
        )


@pytest.mark.parametrize("changes", [
    {"protocol_version": "legacy"}, {"status": "retry_wait"}, {"status": "paused"},
    {"started_at": datetime.now(UTC)}, {"finished_at": datetime.now(UTC)},
    {"attempt_count": 1}, {"lease_generation": 1}, {"checkpoint_version": 1},
    {"checkpoint_json": {}}, {"worker_id": "old"}, {"lease_token": "old"},
    {"heartbeat_at": datetime.now(UTC)}, {"lease_expires_at": datetime.now(UTC)},
    {"pause_requested_at": datetime.now(UTC)}, {"imported_count": 1},
    {"last_failure_category": "unknown"}, {"error_message": "uncertain"},
])
def test_execution_evidence_excludes_first_claim(changes):
    job = ImportJob(protocol_version="b07-v1", status="queued", attempt_count=0,
                    lease_generation=0, checkpoint_version=0, imported_count=0)
    assert ImportLeaseRepository._pristine(job)
    for name, value in changes.items():
        setattr(job, name, value)
    assert not ImportLeaseRepository._pristine(job)
