"""Unused B07 index publication foundation. No provider calls or automatic replay."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import UTC

from sqlalchemy import select

from app.db.models import Artifact
from app.indexing.checkpoint import index_checkpoint
from app.indexing.prepared_index import IndexConfig, IndexSource, PreparedIndex, canonical_json, fingerprint
from app.ingest.prepared_import import PreparedImport
from app.repositories.artifact_chunks import ArtifactChunkRepository
from app.repositories.import_leases import Lease
from app.repositories.import_publication import ImportArtifactPublisher, PublicationConflict


@dataclass(frozen=True)
class IndexReceipt:
    job_id: str
    artifact_id: int
    operation_key: str
    payload_fingerprint: str
    checkpoint_version: int
    chunk_ids: tuple[int, ...]


class ImportIndexPublisher(ImportArtifactPublisher):
    """Share source fencing and transaction ownership; bound index payloads separately.

    max_artifacts bounds both source batch and complete workspace inventory.
    max_payload_bytes bounds the source batch and detached workspace content.
    No default production limits are supplied by this unused adapter.
    """

    def __init__(self, session_factory, policy, *, max_artifacts: int, max_payload_bytes: int,
                 max_chunks: int, max_index_payload_bytes: int, max_checkpoint_bytes: int):
        super().__init__(session_factory, policy, max_artifacts=max_artifacts, max_payload_bytes=max_payload_bytes)
        if any(type(value) is not int or value <= 0 for value in (
            max_chunks, max_index_payload_bytes, max_checkpoint_bytes,
        )):
            raise ValueError("Index publication requires explicit positive budgets")
        self._max_chunks = max_chunks
        self._max_index_payload_bytes = max_index_payload_bytes
        self._max_checkpoint_bytes = max_checkpoint_bytes

    def _sources(self, session, batch) -> tuple[IndexSource, ...]:
        rows = session.scalars(select(Artifact).where(Artifact.workspace_id == batch.workspace_id)
                               .order_by(Artifact.id).limit(self._max_artifacts + 1)).all()
        if len(rows) > self._max_artifacts:
            raise PublicationConflict("Workspace index inventory exceeds Artifact budget")
        sources = tuple(IndexSource(batch.workspace_id, row.id, row.content) for row in rows)
        if sum(len(source.content.encode("utf-8")) for source in sources) > self._max_payload_bytes:
            raise PublicationConflict("Workspace index content exceeds byte budget")
        return sources

    def _check_checkpoint_budget(self, checkpoint):
        if len(canonical_json(checkpoint).encode("utf-8")) > self._max_checkpoint_bytes:
            raise PublicationConflict("Index checkpoint exceeds byte budget")

    def _state(self, session, job, source_key, batch, source_fingerprint):
        if self._read_checkpoint(session, job, source_key, source_fingerprint, batch) is None:
            raise PublicationConflict("Index publication requires committed source publication")
        self._check_checkpoint_budget(job.checkpoint_json)
        return index_checkpoint(job.checkpoint_json, job.checkpoint_version)

    @staticmethod
    def _verify_manifest(state, sources, config):
        if (state["config"] != asdict(config)
                or state["manifest"] != [source.manifest_entry() for source in sources]):
            raise PublicationConflict("Workspace content, inventory or index configuration changed")

    def begin(self, lease: Lease, *, source_key: str, batch: PreparedImport,
              config: IndexConfig) -> tuple[IndexSource, ...]:
        """Commit the complete inventory, return detached content; no provider work.

        Read the receipt for each unit before preparing external output. A missing
        receipt is not authority to replay a previously dispatched provider request.
        """
        source_fingerprint = self._validate_batch(source_key, batch)
        config.__post_init__()
        with self._publication_transaction() as session:
            job, now = self._admit(session, lease, batch)
            state = self._state(session, job, source_key, batch, source_fingerprint)
            sources = self._sources(session, batch)
            if state is None:
                checkpoint = deepcopy(job.checkpoint_json)
                manifest = [source.manifest_entry() for source in sources]
                checkpoint["index_publication"] = {
                    "manifest": manifest, "config": asdict(config), "completed": {},
                    "manifest_fingerprint": fingerprint({"manifest": manifest, "config": asdict(config)}),
                }
                checkpoint["stage"] = "indexing" if sources else "indexed"
                self._check_checkpoint_budget(checkpoint)
                job.checkpoint_json = checkpoint
                job.checkpoint_version = 2
                job.updated_at = now.astimezone(UTC).replace(tzinfo=None)
                session.flush()
            else:
                self._verify_manifest(state, sources, config)
        return sources

    def _validate_prepared(self, prepared):
        if not isinstance(prepared, PreparedIndex):
            raise ValueError("Index publication requires a PreparedIndex")
        if (not isinstance(prepared.chunks_json, str)
                or len(prepared.chunks_json.encode("utf-8")) > self._max_index_payload_bytes):
            raise ValueError("Prepared index exceeds byte budget")
        if (not isinstance(prepared.source, IndexSource)
                or len(prepared.source.content.encode("utf-8")) > self._max_payload_bytes):
            raise ValueError("Prepared index source exceeds byte budget")
        records = prepared.validate()
        if len(records) > self._max_chunks:
            raise ValueError("Prepared index exceeds chunk budget")
        return records

    def _verify_unit(self, session, batch, state, source, config):
        if source.workspace_id != batch.workspace_id:
            raise PublicationConflict("Index source belongs to another workspace")
        if state is None:
            raise PublicationConflict("Index inventory must be committed before index publication")
        sources = self._sources(session, batch)
        self._verify_manifest(state, sources, config)
        if source not in sources:
            raise PublicationConflict("Prepared index content does not match workspace inventory")

    @staticmethod
    def _receipt(session, job, state, source, config, prepared=None):
        record = state["completed"].get(str(source.artifact_id))
        if record is None:
            return None
        identity = PreparedIndex(source, config, "[]").operation_key()
        rows = ArtifactChunkRepository(session).list_for_artifact(source.artifact_id)
        actual = [{"chunk_index": row.chunk_index, "content": row.content,
                   "metadata_json": row.metadata_json, "embedding": row.embedding} for row in rows]
        try:
            actual_prepared = PreparedIndex(source, config, canonical_json(actual))
            actual_prepared.validate()
        except (ValueError, TypeError) as exc:
            raise PublicationConflict("Stored index no longer proves the recorded outcome") from exc
        if (record["operation_key"] != identity
                or record["chunk_ids"] != [row.id for row in rows]
                or record["payload_fingerprint"] != actual_prepared.payload_fingerprint()
                or (prepared is not None and record["payload_fingerprint"] != prepared.payload_fingerprint())):
            raise PublicationConflict("Index operation or stored effects conflict with receipt")
        return IndexReceipt(job.job_id, source.artifact_id, identity, record["payload_fingerprint"],
                            record["checkpoint_version"], tuple(record["chunk_ids"]))

    def publish_index(self, lease: Lease, *, source_key: str, batch: PreparedImport,
                      prepared: PreparedIndex) -> IndexReceipt:
        source_fingerprint = self._validate_batch(source_key, batch)
        records = self._validate_prepared(prepared)
        with self._publication_transaction() as session:
            job, now = self._admit(session, lease, batch)
            state = self._state(session, job, source_key, batch, source_fingerprint)
            self._verify_unit(session, batch, state, prepared.source, prepared.config)
            receipt = self._receipt(session, job, state, prepared.source, prepared.config, prepared)
            if receipt is None:
                rows = ArtifactChunkRepository(session).replace_for_artifact(prepared.source.artifact_id, records)
                version = job.checkpoint_version + 1
                record = {"operation_key": prepared.operation_key(),
                          "payload_fingerprint": prepared.payload_fingerprint(),
                          "checkpoint_version": version, "chunk_ids": [row.id for row in rows]}
                checkpoint = deepcopy(job.checkpoint_json)
                completed = checkpoint["index_publication"]["completed"]
                completed[str(prepared.source.artifact_id)] = record
                checkpoint["stage"] = "indexed" if len(completed) == len(state["manifest"]) else "indexing"
                self._check_checkpoint_budget(checkpoint)
                job.checkpoint_json = checkpoint
                job.checkpoint_version = version
                job.updated_at = now.astimezone(UTC).replace(tzinfo=None)
                session.flush()
                receipt = IndexReceipt(job.job_id, prepared.source.artifact_id, record["operation_key"],
                                       record["payload_fingerprint"], version, tuple(record["chunk_ids"]))
        return receipt

    def read_index_receipt(self, job_id: str, *, source_key: str, batch: PreparedImport,
                           source: IndexSource, config: IndexConfig) -> IndexReceipt | None:
        """Verify a committed unit after lease loss. Absence never permits automatic replay."""
        source_fingerprint = self._validate_batch(source_key, batch)
        source.__post_init__()
        config.__post_init__()
        with self._transaction() as session:
            job, _ = self._lock_target(session, job_id, batch)
            if job is None:
                return None
            # Original source-only checkpoint proves no index receipt exists.
            state = self._state(session, job, source_key, batch, source_fingerprint)
            if state is None:
                return None
            self._verify_unit(session, batch, state, source, config)
            return self._receipt(session, job, state, source, config)
