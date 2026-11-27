"""Detached source snapshots shared by legacy imports and future fenced execution."""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime
import hashlib
import json

from app.ingest.github_types import GitHubArtifactPayload, GitHubImportResult


def canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


@dataclass(frozen=True)
class PreparedArtifact:
    artifact_type: str
    source_id: str
    repo: str
    title: str | None
    content: str
    author: str | None
    url: str | None
    timestamp: datetime | None
    metadata_json: str

    @classmethod
    def from_payload(cls, payload: GitHubArtifactPayload) -> PreparedArtifact:
        return cls(payload.artifact_type, payload.source_id, payload.repo, payload.title,
                   payload.content, payload.author, payload.url, payload.timestamp,
                   canonical_json(payload.metadata_json))

    def upsert_values(self, workspace_id: int) -> dict:
        values = asdict(self)
        values["workspace_id"] = workspace_id
        values["metadata_json"] = json.loads(self.metadata_json)
        return values

    def identity_record(self) -> dict:
        values = asdict(self)
        values["timestamp"] = self.timestamp.isoformat() if self.timestamp is not None else None
        values["metadata_json"] = json.loads(self.metadata_json)
        return values


@dataclass(frozen=True)
class PreparedImport:
    workspace_id: int
    owner_scope: str
    repo: str
    mode: str
    source_since: str | None
    artifacts: tuple[PreparedArtifact, ...]
    result_json: str

    def result(self) -> GitHubImportResult:
        return GitHubImportResult(**json.loads(self.result_json))

    def identity_json(self) -> str:
        # This digest IS the publication operation's immutable payload identity.
        # Include capture metadata: retry the same snapshot, never refetch and
        # pretend a new capture is the previous operation.
        records = sorted((item.identity_record() for item in self.artifacts),
                         key=lambda item: (item["artifact_type"], item["source_id"]))
        payload = {"schema_version": 1, "workspace_id": self.workspace_id,
                   "owner_scope": self.owner_scope, "repo": self.repo, "mode": self.mode,
                   "source_since": self.source_since, "artifacts": records,
                   "result": json.loads(self.result_json)}
        return canonical_json(payload)

    def fingerprint(self) -> str:
        return hashlib.sha256(self.identity_json().encode("utf-8")).hexdigest()
