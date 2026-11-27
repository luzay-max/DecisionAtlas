"""Detached index preparation. No Session, retry policy or provider dispatch ledger."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import math

from app.indexing.chunker import chunk_text
from app.indexing.embedder import Embedder


CHUNKER_VERSION = "structured-sections-v1"


def canonical_json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def fingerprint(value) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class IndexConfig:
    provider: str
    model: str
    model_version: str
    config_fingerprint: str
    dimensions: int
    max_chars: int = 400
    overlap_chars: int = 80
    chunker_version: str = CHUNKER_VERSION

    def __post_init__(self):
        for value in (self.provider, self.model, self.model_version, self.config_fingerprint):
            if not isinstance(value, str) or not value or value != value.strip() or len(value) > 256:
                raise ValueError("Index configuration requires explicit unpadded version identities")
        if (self.chunker_version != CHUNKER_VERSION or type(self.dimensions) is not int
                or self.dimensions <= 0 or type(self.max_chars) is not int or self.max_chars <= 0
                or type(self.overlap_chars) is not int or not 0 <= self.overlap_chars < self.max_chars):
            raise ValueError("Invalid index dimensions or implemented chunker configuration")


@dataclass(frozen=True)
class IndexSource:
    workspace_id: int
    artifact_id: int
    content: str

    def __post_init__(self):
        if (any(type(value) is not int or value <= 0 for value in (self.workspace_id, self.artifact_id))
                or not isinstance(self.content, str)):
            raise ValueError("Index source requires a detached Artifact identity and content")

    def manifest_entry(self) -> dict:
        return {"artifact_id": self.artifact_id, "content_hash": content_hash(self.content)}


@dataclass(frozen=True)
class PreparedIndex:
    source: IndexSource
    config: IndexConfig
    chunks_json: str

    def operation_key(self) -> str:
        return fingerprint({"workspace_id": self.source.workspace_id,
                            **self.source.manifest_entry(), "config": asdict(self.config)})

    def payload_fingerprint(self) -> str:
        return fingerprint({"operation_key": self.operation_key(), "chunks": self.records()})

    def records(self) -> list[dict]:
        return json.loads(self.chunks_json)

    def validate(self) -> list[dict]:
        if not isinstance(self.source, IndexSource) or not isinstance(self.config, IndexConfig):
            raise ValueError("Invalid prepared index identity")
        self.source.__post_init__()
        self.config.__post_init__()
        records = self.records()
        expected = _chunk_records(self.source, self.config)
        if not isinstance(records, list) or len(records) != len(expected):
            raise ValueError("Prepared index does not cover the complete chunk sequence")
        for actual, chunk in zip(records, expected):
            if not isinstance(actual, dict) or set(actual) != {*chunk, "embedding"}:
                raise ValueError("Invalid prepared chunk structure")
            if (type(actual["chunk_index"]) is not int
                    or any(actual[key] != value for key, value in chunk.items())):
                raise ValueError("Prepared chunks do not match content and chunker version")
            _validate_vector(actual["embedding"], self.config.dimensions)
        return records


def _chunk_records(source: IndexSource, config: IndexConfig) -> list[dict]:
    return [chunk.to_record(chunk_index=index) for index, chunk in enumerate(
        chunk_text(source.content, max_chars=config.max_chars, overlap_chars=config.overlap_chars)
    )]


def _validate_vector(vector, dimensions: int) -> None:
    if (not isinstance(vector, list) or len(vector) != dimensions
            or any(type(value) not in (int, float) or not math.isfinite(value) for value in vector)):
        raise ValueError("Embedding must have the configured dimension and finite numeric elements")


def prepare_artifact_index(*, source: IndexSource, config: IndexConfig, embedder: Embedder) -> PreparedIndex:
    """Compute once outside publication. Unknown provider outcomes are never retried here.

    The caller supplies the effective provider/model version; config contains no
    credential identity. Runtime use requires the separate provider-operation ledger.
    """
    source.__post_init__()
    config.__post_init__()
    records = _chunk_records(source, config)
    embeddings = embedder.embed([row["content"] for row in records]) if records else []
    if not isinstance(embeddings, list) or len(embeddings) != len(records):
        raise ValueError("Embedding response must cover every chunk exactly once")
    for row, vector in zip(records, embeddings):
        _validate_vector(vector, config.dimensions)
        row["embedding"] = [float(value) for value in vector]
    return PreparedIndex(source, config, canonical_json(records))
