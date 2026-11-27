"""First source-batch publication only; deliberately disconnected from runtime.

Callers prepare sources outside this repository. No callbacks, provider calls,
automatic retries, recovery claims or arbitrary caller-owned Sessions are used.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json

from sqlalchemy import event, func, or_, select
from sqlalchemy.orm import Session

from app.db.models import Artifact, ImportJob, Workspace
from app.ingest.prepared_import import PreparedArtifact, PreparedImport
from app.indexing.checkpoint import index_checkpoint
from app.repositories.artifacts import ArtifactRepository
from app.repositories.import_admission import ensure_not_quarantined, lock_owner_admission, validate_workspace_identity
from app.repositories.import_jobs import BLOCKING_IMPORT_STATUSES
from app.repositories.import_leases import ImportLeaseRepository, Lease, LeasePolicy, PROTOCOL_VERSION
from app.repository_identity import canonical_github_repository


class PublicationConflict(ValueError):
    """Conflicting or unverifiable publication requires reconciliation, not replay."""


class PublicationOwnershipLost(ValueError):
    """The supplied owner cannot admit a new source write unit."""


@dataclass(frozen=True)
class PublicationReceipt:
    job_id: str
    operation_key: str
    batch_fingerprint: str
    checkpoint_version: int
    artifact_ids: tuple[int, ...]


class ImportArtifactPublisher(ImportLeaseRepository):
    """Reuse lease transaction bounds; add a single typed domain write unit."""

    def __init__(self, session_factory: Callable[[], Session], policy: LeasePolicy, *,
                 max_artifacts: int, max_payload_bytes: int) -> None:
        super().__init__(session_factory, policy)
        if any(type(value) is not int or value <= 0 for value in (max_artifacts, max_payload_bytes)):
            raise ValueError("Publication requires explicit positive batch budgets")
        self._max_artifacts = max_artifacts
        self._max_payload_bytes = max_payload_bytes

    @contextmanager
    def _publication_transaction(self):
        with self._transaction() as session:
            ready = False
            transaction = session.get_transaction()

            def guard_commit(current):
                if not ready:
                    raise RuntimeError("Source repositories must not commit a publication transaction")

            event.listen(session, "before_commit", guard_commit)
            yield session
            # Detect an explicit rollback/replacement without intercepting
            # SQLAlchemy's automatic rollback or masking database exceptions.
            if session.get_transaction() is not transaction or not session.is_active:
                raise RuntimeError("Source repositories must not roll back a publication transaction")
            ready = True

    def _validate_batch(self, operation_key: str, batch: PreparedImport) -> str:
        if (not isinstance(operation_key, str) or not operation_key
                or operation_key != operation_key.strip() or len(operation_key) > 128):
            raise ValueError("Publication requires an unpadded operation key of at most 128 characters")
        if (not isinstance(batch, PreparedImport) or type(batch.workspace_id) is not int
                or batch.workspace_id <= 0 or not isinstance(batch.owner_scope, str)
                or not batch.owner_scope or batch.owner_scope != batch.owner_scope.strip()
                or batch.mode not in ("full", "since_last_sync")
                or not isinstance(batch.artifacts, tuple) or len(batch.artifacts) > self._max_artifacts):
            raise ValueError("Invalid prepared import target, mode or batch budget")
        repo = canonical_github_repository(batch.repo)
        if repo is None or (batch.mode == "full" and batch.source_since is not None):
            raise ValueError("Invalid prepared import repository or source window")
        if batch.source_since is not None:
            datetime.fromisoformat(batch.source_since)
        identities = set()
        for item in batch.artifacts:
            if (not isinstance(item, PreparedArtifact) or item.artifact_type not in ("issue", "pr", "commit", "doc")
                    or not isinstance(item.source_id, str) or not item.source_id.strip()
                    or item.source_id != item.source_id.strip() or len(item.source_id) > 255
                    or canonical_github_repository(item.repo) != repo or not isinstance(item.content, str)
                    or (item.timestamp is not None and not isinstance(item.timestamp, datetime))):
                raise ValueError("Invalid prepared source identity or content")
            for value, limit in ((item.title, None), (item.author, 255), (item.url, 512)):
                if value is not None and (not isinstance(value, str) or (limit is not None and len(value) > limit)):
                    raise ValueError("Invalid prepared source field")
            if not isinstance(json.loads(item.metadata_json), dict):
                raise ValueError("Prepared source metadata must be an object")
            identity = (item.artifact_type, item.source_id)
            if identity in identities:
                raise PublicationConflict("Prepared batch contains duplicate source identities")
            identities.add(identity)
        try:
            result = batch.result()
            counts = dict.fromkeys(("issue", "pr", "commit", "doc"), 0)
            counts.update(Counter(item.artifact_type for item in batch.artifacts))
            if (type(result.imported_count) is not int or result.imported_count != len(batch.artifacts)
                    or result.artifact_counts != counts
                    or any(type(value) is not int for value in result.artifact_counts.values())
                    or type(result.imported_document_count) is not int or result.imported_document_count != counts["doc"]
                    or type(result.selected_document_count) is not int or result.selected_document_count != counts["doc"]):
                raise ValueError("Prepared summary does not describe the complete source batch")
            for mapping in (result.skipped_document_counts, result.selected_document_categories):
                if not isinstance(mapping, dict) or any(
                    not isinstance(key, str) or type(value) is not int or value < 0 for key, value in mapping.items()
                ):
                    raise ValueError("Invalid prepared source summary")
            encoded = batch.identity_json().encode("utf-8")
        except (TypeError, AttributeError) as exc:
            raise ValueError("Invalid prepared import summary") from exc
        if len(encoded) > self._max_payload_bytes:
            raise ValueError("Prepared import exceeds the publication byte budget")
        return hashlib.sha256(encoded).hexdigest()

    def _lock_target(self, session: Session, job_id: str, batch: PreparedImport) -> tuple[ImportJob | None, datetime]:
        # Keep admission/claim lock order. No Session or ORM row escapes.
        lock_owner_admission(session, batch.owner_scope)
        workspace = session.scalar(select(Workspace).where(Workspace.id == batch.workspace_id).with_for_update())
        if workspace is None or not (workspace.repo_identity or workspace.repo_url):
            raise PublicationConflict("Publication workspace identity is missing")
        validate_workspace_identity(workspace, owner_scope=batch.owner_scope, repo=batch.repo)
        job, now = self._locked_job(session, job_id)
        if job is not None and (job.workspace_id != batch.workspace_id
                               or canonical_github_repository(job.repo) != canonical_github_repository(batch.repo)
                               or job.mode != batch.mode or job.protocol_version != PROTOCOL_VERSION):
            raise PublicationConflict("Publication job does not match the prepared target")
        return job, now

    def publish(self, lease: Lease, *, operation_key: str, batch: PreparedImport) -> PublicationReceipt:
        fingerprint = self._validate_batch(operation_key, batch)
        with self._publication_transaction() as session:
            job, now = self._admit(session, lease, batch)
            receipt = self._read_checkpoint(session, job, operation_key, fingerprint, batch)
            if receipt is None:
                self._preflight_history(session, batch)
                artifacts = ArtifactRepository(session)
                transaction = session.get_transaction()
                # Deterministic ordering also stabilizes receipts across callers.
                ids = []
                for item in sorted(batch.artifacts, key=lambda item: (item.artifact_type, item.source_id)):
                    values = item.upsert_values(batch.workspace_id)
                    # Artifact audit/source timestamp columns are UTC-naive.
                    values["timestamp"] = _comparison_value(values["timestamp"])
                    artifact = artifacts.upsert(**values)
                    if session.get_transaction() is not transaction or not session.is_active:
                        raise RuntimeError("Source repositories must not roll back a publication transaction")
                    ids.append(artifact.id)
                ids = tuple(ids)
                job.checkpoint_version = 1
                job.checkpoint_json = {
                    "schema_version": 1, "stage": "artifacts_published",
                    "artifact_publication": {"operation_key": operation_key, "batch_fingerprint": fingerprint,
                                             "artifact_ids": list(ids)},
                }
                job.imported_count = len(ids)
                job.updated_at = now.astimezone(UTC).replace(tzinfo=None)
                session.flush()
                receipt = PublicationReceipt(job.job_id, operation_key, fingerprint, 1, ids)
        # A failed/unknown commit never returns a successful receipt or retries.
        return receipt

    def _admit(self, session: Session, lease: Lease, batch: PreparedImport) -> tuple[ImportJob, datetime]:
        job, now = self._lock_target(session, lease.job_id, batch)
        if (job is None or job.status != "running" or job.pause_requested_at is not None
                or (job.worker_id, job.lease_token, job.lease_generation)
                != (lease.worker_id, lease.token, lease.generation)
                or job.lease_expires_at is None or now >= job.lease_expires_at):
            raise PublicationOwnershipLost("Publication requires live running ownership without pause intent")
        ensure_not_quarantined(session, owner_scope=batch.owner_scope, repo=batch.repo)
        conflict = session.scalar(select(ImportJob.id).where(
            ImportJob.workspace_id == batch.workspace_id, ImportJob.id != job.id,
            ImportJob.status.in_(BLOCKING_IMPORT_STATUSES),
        ).limit(1))
        if conflict is not None:
            raise PublicationConflict("Another unresolved import blocks publication")
        return job, now

    def read_receipt(self, job_id: str, *, operation_key: str, batch: PreparedImport) -> PublicationReceipt | None:
        """Reconcile an uncertain outcome without writes, including after expiry.

        None means no first-stage checkpoint was found, NOT permission to retry.
        Conflicting or changed effects raise PublicationConflict for inspection.
        """
        fingerprint = self._validate_batch(operation_key, batch)
        with self._transaction() as session:
            job, _ = self._lock_target(session, job_id, batch)
            receipt = None if job is None else self._read_checkpoint(session, job, operation_key, fingerprint, batch)
        return receipt

    @staticmethod
    def _preflight_history(session: Session, batch: PreparedImport) -> None:
        ambiguous = session.scalar(select(Artifact.id).where(
            Artifact.workspace_id == batch.workspace_id,
            or_(Artifact.source_id.is_(None), func.btrim(Artifact.source_id, " \t\r\n\v\f") == "",
                Artifact.source_id != func.btrim(Artifact.source_id, " \t\r\n\v\f")),
        ).limit(1))
        duplicates = session.execute(select(Artifact.type, Artifact.source_id).where(
            Artifact.workspace_id == batch.workspace_id,
        ).group_by(Artifact.type, Artifact.source_id).having(func.count() > 1).limit(1)).first()
        if ambiguous is not None or duplicates is not None:
            raise PublicationConflict("Historical Artifact identities require operator reconciliation")
        repo = canonical_github_repository(batch.repo)
        for stored_repo in session.scalars(select(Artifact.repo).where(Artifact.workspace_id == batch.workspace_id)):
            if canonical_github_repository(stored_repo) != repo:
                raise PublicationConflict("Historical Artifact repository does not match publication")

    @staticmethod
    def _read_checkpoint(session: Session, job: ImportJob, operation_key: str, fingerprint: str,
                         batch: PreparedImport) -> PublicationReceipt | None:
        checkpoint = job.checkpoint_json
        if checkpoint is None:
            if job.checkpoint_version != 0 or job.imported_count != 0:
                raise PublicationConflict("Publication checkpoint is missing or inconsistent")
            return None
        if (not isinstance(checkpoint, dict) or type(checkpoint.get("schema_version")) is not int
                or checkpoint.get("schema_version") != 1):
            raise PublicationConflict("Unsupported publication checkpoint")
        try:
            index_checkpoint(checkpoint, job.checkpoint_version)
        except ValueError as exc:
            raise PublicationConflict("Unsupported publication checkpoint") from exc
        record = checkpoint.get("artifact_publication")
        if (not isinstance(record, dict) or record.get("operation_key") != operation_key
                or record.get("batch_fingerprint") != fingerprint):
            raise PublicationConflict("Publication operation identity conflicts with its checkpoint")
        ImportArtifactPublisher._preflight_history(session, batch)
        ids = record.get("artifact_ids")
        if (not isinstance(ids, list) or len(ids) != len(batch.artifacts)
                or any(type(value) is not int or value <= 0 for value in ids)
                or len(set(ids)) != len(ids) or job.imported_count != len(ids)):
            raise PublicationConflict("Publication receipt is inconsistent")
        stored = {item.id: item for item in session.scalars(select(Artifact).where(
            Artifact.workspace_id == batch.workspace_id, Artifact.id.in_(ids),
        ))}
        for artifact_id, expected in zip(ids, sorted(batch.artifacts, key=lambda item: (item.artifact_type, item.source_id))):
            actual = stored.get(artifact_id)
            values = expected.upsert_values(batch.workspace_id)
            values["type"] = values.pop("artifact_type")
            if values["title"] and len(values["title"]) > 500:
                values["title"] = values["title"][:497] + "..."
            if actual is None or any(
                _comparison_value(getattr(actual, key)) != _comparison_value(value) for key, value in values.items()
            ):
                raise PublicationConflict("Published source rows no longer prove the recorded outcome")
        return PublicationReceipt(job.job_id, operation_key, fingerprint, 1, tuple(ids))


def _comparison_value(value):
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value
