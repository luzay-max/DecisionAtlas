"""Shape validation shared by source and index receipt readers."""
from __future__ import annotations

from dataclasses import asdict

from app.indexing.prepared_index import IndexConfig, fingerprint


def _digest(value) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def index_checkpoint(checkpoint: dict, version: int) -> dict | None:
    """Return validated index state or None for the original source checkpoint."""
    if type(version) is not int:
        raise ValueError("Invalid checkpoint version")
    if checkpoint.get("stage") == "artifacts_published":
        if version != 1 or "index_publication" in checkpoint:
            raise ValueError("Invalid source checkpoint transition")
        return None
    state = checkpoint.get("index_publication")
    if checkpoint.get("stage") not in ("indexing", "indexed") or not isinstance(state, dict):
        raise ValueError("Unsupported index checkpoint")
    try:
        config = IndexConfig(**state["config"])
        if state["config"] != asdict(config):
            raise ValueError("Index checkpoint requires the complete effective configuration")
        manifest = state["manifest"]
        completed = state["completed"]
        if not isinstance(manifest, list) or not isinstance(completed, dict):
            raise ValueError("Invalid index inventory")
        ids = []
        for entry in manifest:
            if (not isinstance(entry, dict) or set(entry) != {"artifact_id", "content_hash"}
                    or type(entry["artifact_id"]) is not int or entry["artifact_id"] <= 0
                    or not _digest(entry["content_hash"])):
                raise ValueError("Invalid index inventory member")
            ids.append(entry["artifact_id"])
        if ids != sorted(set(ids)) or not set(completed) <= {str(value) for value in ids}:
            raise ValueError("Invalid index completion inventory")
        if version != 2 + len(completed):
            raise ValueError("Index version does not match committed units")
        if (checkpoint["stage"] == "indexed") != (len(completed) == len(manifest)):
            raise ValueError("Index stage does not match committed units")
        if state["manifest_fingerprint"] != fingerprint({"manifest": manifest, "config": state["config"]}):
            raise ValueError("Index inventory identity changed")
        versions = []
        for record in completed.values():
            if (not isinstance(record, dict) or not _digest(record.get("operation_key"))
                    or not _digest(record.get("payload_fingerprint"))
                    or type(record.get("checkpoint_version")) is not int
                    or not isinstance(record.get("chunk_ids"), list)
                    or any(type(value) is not int or value <= 0 for value in record["chunk_ids"])
                    or len(set(record["chunk_ids"])) != len(record["chunk_ids"])):
                raise ValueError("Invalid index receipt")
            versions.append(record["checkpoint_version"])
        if sorted(versions) != list(range(3, version + 1)):
            raise ValueError("Invalid index receipt versions")
    except (KeyError, TypeError) as exc:
        raise ValueError("Malformed index checkpoint") from exc
    return state
