"""Local preparation contracts. PostgreSQL owns the fencing/concurrency evidence."""
from dataclasses import FrozenInstanceError, replace
from datetime import UTC, datetime
import json

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.indexing.checkpoint import index_checkpoint
from app.indexing.embedder import FakeEmbedder
from app.indexing.prepared_index import IndexConfig, IndexSource, prepare_artifact_index
from app.repositories.import_index_publication import ImportIndexPublisher
from app.repositories.import_leases import Lease, LeasePolicy
from test_import_publication import batch


def config(**changes):
    return replace(IndexConfig("synthetic", "fake", "v1", "effective-config-v1", 2), **changes)


def prepared(content="Synthetic content", **changes):
    return prepare_artifact_index(source=IndexSource(1, 1, content), config=config(**changes), embedder=FakeEmbedder())


def publisher(factory, **changes):
    budgets = dict(max_artifacts=20, max_payload_bytes=100_000, max_chunks=100,
                   max_index_payload_bytes=100_000, max_checkpoint_bytes=100_000)
    return ImportIndexPublisher(factory, LeasePolicy(60, 1000, 2000, 4000), **(budgets | changes))


def test_preparation_detaches_mutable_provider_output_and_records():
    vectors = [[1.0, 2.0]]
    class MutableEmbedder:
        def embed(self, texts):
            assert texts == ["# Heading\nContent"]
            return vectors
    result = prepare_artifact_index(source=IndexSource(1, 2, "# Heading\nContent"), config=config(), embedder=MutableEmbedder())
    vectors[0][0] = 99
    rows = result.records()
    rows[0]["metadata_json"]["heading_path"].append("Changed")
    assert result.validate()[0]["embedding"] == [1.0, 2.0]
    assert result.records()[0]["metadata_json"]["heading_path"] == ["Heading"]
    with pytest.raises(FrozenInstanceError):
        result.chunks_json = "[]"


def test_empty_preparation_never_calls_provider():
    class Forbidden:
        def embed(self, texts):
            pytest.fail("Empty content must not dispatch")
    result = prepare_artifact_index(source=IndexSource(1, 1, " \n"), config=config(), embedder=Forbidden())
    assert result.validate() == []
    assert result.operation_key() != prepared("").operation_key()  # Exact content revision, including whitespace.


@pytest.mark.parametrize("vectors", [[], [[1, 2], [3, 4]], [[]], [[1]], [[1, 2, 3]],
                                    [[True, 1]], [[None, 1]], [["1", 2]], [[float("nan"), 1]], [[float("inf"), 1]]])
def test_invalid_provider_output_is_rejected(vectors):
    class Invalid:
        def embed(self, texts):
            return vectors
    with pytest.raises(ValueError):
        prepare_artifact_index(source=IndexSource(1, 1, "body"), config=config(), embedder=Invalid())


def test_provider_failure_propagates_without_retry():
    calls = []
    class Unknown:
        def embed(self, texts):
            calls.append(texts)
            raise TimeoutError("Synthetic unknown provider result")
    with pytest.raises(TimeoutError):
        prepare_artifact_index(source=IndexSource(1, 1, "body"), config=config(), embedder=Unknown())
    assert len(calls) == 1


@pytest.mark.parametrize("change", [{"provider": "other"}, {"model": "other"}, {"model_version": "v2"},
                                   {"config_fingerprint": "changed"}, {"max_chars": 200}, {"overlap_chars": 0}])
def test_configuration_is_part_of_operation_identity(change):
    assert prepared().operation_key() != prepared(**change).operation_key()


@pytest.mark.parametrize("change", [{"dimensions": True}, {"dimensions": 0}, {"model_version": ""},
                                   {"provider": " padded"}, {"chunker_version": "unknown"},
                                   {"max_chars": 0}, {"overlap_chars": -1}, {"overlap_chars": 400}])
def test_invalid_config_rejected(change):
    with pytest.raises(ValueError):
        config(**change)


@pytest.mark.parametrize("change", ["index", "content", "metadata", "duplicate", "extra"])
def test_forged_chunk_payload_is_rejected_before_transaction(change):
    result = prepared()
    rows = result.records()
    if change == "duplicate":
        rows *= 2
    elif change == "extra":
        rows[0]["unrecognized"] = 1
    elif change == "index":
        rows[0]["chunk_index"] = True
    elif change == "content":
        rows[0]["content"] = "forged"
    else:
        rows[0]["metadata_json"] = {}
    def forbidden():
        pytest.fail("Invalid chunks must not open a Session")
    with pytest.raises(ValueError):
        publisher(forbidden).publish_index(Lease("job", "worker", "token", 1, datetime.now(UTC)),
            source_key="source", batch=batch(), prepared=replace(result, chunks_json=json.dumps(rows)))


@pytest.mark.parametrize("operation", ["begin", "publish_index", "read_index_receipt"])
def test_sqlite_is_refused_before_sql(operation):
    engine = create_engine("sqlite://")
    statements = []
    event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
    repo = publisher(lambda: Session(engine))
    args = dict(source_key="source", batch=batch())
    lease = Lease("job", "worker", "token", 1, datetime.now(UTC))
    with pytest.raises(RuntimeError, match="PostgreSQL 17"):
        if operation == "begin":
            repo.begin(lease, config=config(), **args)
        elif operation == "publish_index":
            repo.publish_index(lease, prepared=prepared(), **args)
        else:
            repo.read_index_receipt("job", source=prepared().source, config=config(), **args)
    assert statements == []
    engine.dispose()


def test_explicit_budgets_and_prepared_payload_limits():
    for name in ("max_chunks", "max_index_payload_bytes", "max_checkpoint_bytes"):
        with pytest.raises(ValueError):
            publisher(lambda: None, **{name: 0})
    def forbidden():
        pytest.fail("Oversized index must not open a transaction")
    for limits, result in (({"max_index_payload_bytes": 1}, prepared()),
                           ({"max_chunks": 1}, prepared("A" * 500))):
        with pytest.raises(ValueError, match="budget"):
            publisher(forbidden, **limits).publish_index(
                Lease("job", "worker", "token", 1, datetime.now(UTC)),
                source_key="source", batch=batch(), prepared=result)


def test_checkpoint_refuses_false_completion_and_unknown_transitions():
    assert index_checkpoint({"stage": "artifacts_published"}, 1) is None
    for state, version in (({"stage": "artifacts_published", "index_publication": {}}, 1),
                           ({"stage": "indexed", "index_publication": {}}, 2),
                           ({"stage": "unknown"}, 1), ({"stage": "artifacts_published"}, True)):
        with pytest.raises(ValueError):
            index_checkpoint(state, version)
