"""Unused PostgreSQL ownership foundations; no worker or domain-write adapter.

Only a future, separately approved producer/cutover may create b07-v1 jobs.
Expired work is parked for reconciliation, never replayed by these primitives.
"""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import secrets

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.db.models import ImportJob, Workspace
from app.repositories.import_admission import (
    ensure_not_quarantined,
    lock_owner_admission,
    validate_workspace_identity,
)
from app.repositories.import_jobs import BLOCKING_IMPORT_STATUSES

PROTOCOL_VERSION = "b07-v1"


@dataclass(frozen=True)
class LeasePolicy:
    """Explicit caller budgets; this slice defines no production timing defaults."""

    lease_seconds: int
    lock_timeout_ms: int
    statement_timeout_ms: int
    transaction_timeout_ms: int

    def __post_init__(self) -> None:
        values = (self.lease_seconds, self.lock_timeout_ms,
                  self.statement_timeout_ms, self.transaction_timeout_ms)
        if any(type(value) is not int or not 0 < value <= 2_147_483_647 for value in values):
            raise ValueError("Lease duration and timeouts must be positive bounded integers")
        if not self.lock_timeout_ms <= self.statement_timeout_ms < self.transaction_timeout_ms:
            raise ValueError("Require lock timeout <= statement timeout < transaction timeout")
        if self.lease_seconds * 1000 <= self.transaction_timeout_ms:
            raise ValueError("Lease duration must exceed the transaction budget")


@dataclass(frozen=True)
class Lease:
    job_id: str
    worker_id: str
    token: str = field(repr=False)
    generation: int
    expires_at: datetime


class ImportLeaseRepository:
    def __init__(self, session_factory: Callable[[], Session], policy: LeasePolicy) -> None:
        self._session_factory = session_factory
        self._policy = policy

    @contextmanager
    def _transaction(self) -> Iterator[Session]:
        with self._session_factory() as session:
            if (session.in_transaction() or session.identity_map or session.new
                    or session.dirty or session.deleted):
                raise RuntimeError("Lease operations require a fresh clean Session")
            if session.get_bind().dialect.name != "postgresql":
                raise RuntimeError("Import leases require PostgreSQL 17; SQLite ownership is not implemented")
            session.connection(execution_options={"isolation_level": "READ COMMITTED"})
            try:
                for setting, value in (
                    ("transaction_timeout", self._policy.transaction_timeout_ms),
                    ("statement_timeout", self._policy.statement_timeout_ms),
                    ("lock_timeout", self._policy.lock_timeout_ms),
                ):
                    session.execute(text("SELECT set_config(:setting, :value, true)"),
                                    {"setting": setting, "value": f"{value}ms"})
                yield session
                session.commit()
            except BaseException:
                try:
                    session.rollback()
                except Exception:
                    # Lost/unknown COMMIT outcomes must retain the original
                    # exception; a failed rollback is no proof of rollback.
                    pass
                raise

    def claim(self, *, worker_id: str, candidate_limit: int = 32) -> Lease | None:
        if (not isinstance(worker_id, str) or not worker_id.strip()
                or worker_id != worker_id.strip() or len(worker_id) > 128):
            raise ValueError("A non-empty unpadded worker identity of at most 128 characters is required")
        if type(candidate_limit) is not int or not 1 <= candidate_limit <= 100:
            raise ValueError("Candidate limit must be an integer between 1 and 100")
        with self._transaction() as session:
            candidates = list(session.execute(
                select(ImportJob.job_id, ImportJob.workspace_id, Workspace.owner_scope)
                .join(Workspace, Workspace.id == ImportJob.workspace_id)
                .where(ImportJob.protocol_version == PROTOCOL_VERSION, ImportJob.status == "queued",
                       or_(ImportJob.available_at.is_(None),
                           ImportJob.available_at <= text("clock_timestamp()")))
                .order_by(ImportJob.available_at.asc().nullsfirst(), ImportJob.created_at, ImportJob.id)
                .limit(candidate_limit)
            ))
        for job_id, workspace_id, owner_scope in candidates:
            # One owner per transaction: do not accumulate locks across candidates.
            with self._transaction() as session:
                lease = self._claim_candidate(session, job_id, workspace_id, owner_scope, worker_id)
            if lease is not None:
                return lease
        return None

    def _claim_candidate(
        self, session: Session, job_id: str, workspace_id: int, owner_scope: str, worker_id: str,
    ) -> Lease | None:
        if not owner_scope or owner_scope != owner_scope.strip():
            return None
        lock_owner_admission(session, owner_scope)
        workspace = session.scalar(select(Workspace).where(Workspace.id == workspace_id)
                                   .with_for_update(skip_locked=True))
        if workspace is None or workspace.owner_scope != owner_scope:
            return None
        job = session.scalar(select(ImportJob).where(ImportJob.job_id == job_id)
                             .with_for_update(skip_locked=True))
        # A separate statement after the job row lock has been granted is mandatory.
        now = session.scalar(text("SELECT clock_timestamp()"))
        if job is None or job.workspace_id != workspace_id or not self._pristine(job):
            return None
        if job.available_at is not None and job.available_at > now:
            return None
        if not (workspace.repo_identity or workspace.repo_url):
            return None
        try:
            validate_workspace_identity(workspace, owner_scope=owner_scope, repo=job.repo)
            ensure_not_quarantined(session, owner_scope=owner_scope, repo=job.repo)
        except ValueError:
            return None
        conflict = session.scalar(select(ImportJob.id).where(
            ImportJob.workspace_id == workspace_id, ImportJob.id != job.id,
            ImportJob.status.in_(BLOCKING_IMPORT_STATUSES),
        ).limit(1))
        if conflict is not None:
            return None
        job.status = "running"
        job.worker_id = worker_id
        job.lease_token = secrets.token_hex(32)
        job.lease_generation += 1
        job.attempt_count += 1
        # Existing audit columns are timestamp-without-timezone; preserve UTC
        # rather than letting PostgreSQL cast timestamptz in its session timezone.
        job.started_at = now.astimezone(UTC).replace(tzinfo=None)
        job.updated_at = job.started_at
        job.heartbeat_at = now
        job.lease_expires_at = now + timedelta(seconds=self._policy.lease_seconds)
        session.flush()
        return self._snapshot(job)

    @staticmethod
    def _pristine(job: ImportJob) -> bool:
        return (
            job.protocol_version == PROTOCOL_VERSION and job.status == "queued"
            and job.attempt_count == job.lease_generation == job.checkpoint_version == job.imported_count == 0
            and all(getattr(job, name) is None for name in (
                "started_at", "finished_at", "worker_id", "lease_token", "heartbeat_at",
                "lease_expires_at", "checkpoint_json", "pause_requested_at",
                "last_failure_category", "error_message",
            ))
        )

    @staticmethod
    def _snapshot(job: ImportJob) -> Lease:
        return Lease(job.job_id, job.worker_id, job.lease_token, job.lease_generation, job.lease_expires_at)

    @staticmethod
    def _locked_job(session: Session, job_id: str) -> tuple[ImportJob | None, datetime]:
        job = session.scalar(select(ImportJob).where(ImportJob.job_id == job_id).with_for_update())
        now = session.scalar(text("SELECT clock_timestamp()"))
        return job, now

    def heartbeat(self, lease: Lease) -> Lease | None:
        with self._transaction() as session:
            job, now = self._locked_job(session, lease.job_id)
            if (job is None or job.protocol_version != PROTOCOL_VERSION
                    or job.status not in ("running", "pause_requested")
                    or (job.worker_id, job.lease_token, job.lease_generation)
                    != (lease.worker_id, lease.token, lease.generation)
                    or job.lease_expires_at is None or now >= job.lease_expires_at):
                return None
            job.heartbeat_at = now
            job.lease_expires_at = now + timedelta(seconds=self._policy.lease_seconds)
            job.updated_at = now.astimezone(UTC).replace(tzinfo=None)
            session.flush()
            result = self._snapshot(job)
        return result

    def invalidate_expired(self, job_id: str) -> bool:
        """Fence expired ownership and park it; never reassign or replay effects."""
        with self._transaction() as session:
            job, now = self._locked_job(session, job_id)
            if (job is None or job.protocol_version != PROTOCOL_VERSION
                    or job.status not in ("running", "pause_requested")
                    or job.lease_expires_at is None or now < job.lease_expires_at):
                return False
            job.lease_generation += 1
            job.status = "manual_intervention"
            job.worker_id = job.lease_token = None
            job.heartbeat_at = job.lease_expires_at = None
            job.last_failure_category = "lease_expired_reconciliation"
            job.updated_at = now.astimezone(UTC).replace(tzinfo=None)
            session.flush()
        return True
