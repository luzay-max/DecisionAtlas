"""Synthetic admission tests; no GitHub, LLM or deployment database calls."""
from __future__ import annotations

import hashlib
import hmac
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.orm import Session

from app.db.models import GitHubAppInstallation, GitHubWebhookDelivery, ImportHistoryQuarantine, ImportJob, Workspace
from app.jobs import import_jobs
from app.main import create_app
from app.repositories.import_admission import ImportHistoryQuarantined, begin_admission, lock_owner_admission
from app.repositories.github_token_access_sources import GitHubTokenAccessSourceRepository
from app.repositories.import_jobs import ImportJobRepository


@pytest.fixture
def database(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'admission.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "synthetic-webhook-secret")
    monkeypatch.setattr(import_jobs, "_preflight_repository_access", lambda **kwargs: None)
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    with Session(engine) as session:
        session.add_all([
            Workspace(slug="github-org-repo", name="Synthetic", owner_scope="local-default",
                      repo_identity="org/repo", repo_url="https://github.com/org/repo",
                      access_source_type="github_app_installation", access_source_ref="12345"),
            GitHubAppInstallation(owner_scope="local-default", installation_id="12345"),
        ])
        session.commit()
    yield engine
    engine.dispose()


def quarantine(engine, *, scope="local-default", repo="org/repo", cleared=False):
    with Session(engine) as session:
        begin_admission(session)
        lock_owner_admission(session, scope)
        session.add(ImportHistoryQuarantine(
            owner_scope=scope, scope_kind="repository" if repo else "owner_scope",
            canonical_repo_key=repo, reason_code="unverifiable_legacy_history",
            status="cleared" if cleared else "active",
            cleared_at=datetime.now(timezone.utc) if cleared else None,
            cleared_by="synthetic-operator" if cleared else None,
            clearance_rationale="Synthetic reconciliation evidence" if cleared else None,
        ))
        session.commit()


def delivery(*, delivery_id="delivery-1", repo="org/repo", event_name="push", action="opened"):
    body = json.dumps({"installation": {"id": 12345}, "repository": {"full_name": repo}, "action": action}).encode()
    signature = "sha256=" + hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()
    return dict(event_name=event_name, delivery_id=delivery_id, body=body, signature=signature)


def counts(engine):
    with Session(engine) as session:
        return (len(list(session.scalars(select(ImportJob)))),
                len(list(session.scalars(select(GitHubWebhookDelivery)))))


def manual(**kwargs):
    return import_jobs.queue_github_import(workspace_slug=None, repo="org/repo", **kwargs)


@pytest.mark.parametrize("repo", ["org/repo", "ORG/REPO", "https://github.com/Org/Repo.git"])
@pytest.mark.parametrize("access_source_type", [None, "public", "github_app_installation", "github_token"])
def test_manual_quarantine_cannot_be_bypassed_by_spelling_or_source(database, repo, access_source_type, monkeypatch):
    quarantine(database)
    def forbidden(**kwargs):
        pytest.fail("quarantined enqueue must not call a provider")
    monkeypatch.setattr(import_jobs, "_preflight_repository_access", forbidden)
    with pytest.raises(ImportHistoryQuarantined):
        import_jobs.queue_github_import(workspace_slug=None, repo=repo, access_source_type=access_source_type)
    assert counts(database) == (0, 0)


def test_owner_quarantine_blocks_other_repository_without_creating_workspace(database):
    quarantine(database, repo=None)
    with pytest.raises(ImportHistoryQuarantined):
        import_jobs.queue_github_import(workspace_slug=None, repo="other/new")
    with Session(database) as session:
        assert len(list(session.scalars(select(Workspace)))) == 1


@pytest.mark.parametrize("scope,repo,cleared", [
    ("other-owner", "org/repo", False), ("local-default", "org/other", False),
    ("local-default", "org/repo", True),
])
def test_other_scope_repository_or_cleared_quarantine_does_not_block(database, scope, repo, cleared):
    quarantine(database, scope=scope, repo=repo, cleared=cleared)
    assert manual()["status"] == "queued"


def test_legacy_start_parks_quarantined_job_without_providers(database, monkeypatch):
    queued = manual()
    quarantine(database)
    def forbidden(*args, **kwargs):
        pytest.fail("quarantined background start must not execute an importer")
    monkeypatch.setattr(import_jobs, "GitHubImporter", forbidden)
    result = import_jobs.run_github_import(job_id=queued["job_id"], workspace_slug=queued["workspace_slug"], repo="org/repo")
    assert result["status"] == "queued"
    assert result["started_at"] is None


def test_manual_api_quarantine_returns_explicit_conflict_without_schedule(database, monkeypatch):
    quarantine(database)
    scheduled = []
    monkeypatch.setattr("app.api.imports.run_github_import", lambda **kwargs: scheduled.append(kwargs))
    response = TestClient(create_app()).post("/imports/github", json={"repo": "org/repo"})
    assert response.status_code == 409
    assert response.json()["detail"]["reason_code"] == "import_history_quarantined"
    assert scheduled == []


def test_legacy_executor_and_repository_cannot_start_new_protocol_job(database, monkeypatch):
    queued = manual()
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        job.protocol_version = "b07-v1"
        session.commit()
        with pytest.raises(ValueError, match="Legacy executor"):
            ImportJobRepository(session).mark_running(job.job_id)
    def forbidden(*args, **kwargs):
        pytest.fail("legacy execution must not call providers for a new-protocol job")
    monkeypatch.setattr(import_jobs, "GitHubImporter", forbidden)
    result = import_jobs.run_github_import(job_id=queued["job_id"], workspace_slug=queued["workspace_slug"], repo="org/repo")
    assert result["status"] == "queued" and result["started_at"] is None


@pytest.mark.parametrize("status", ["pause_requested", "retry_wait", "manual_intervention"])
def test_unresolved_new_protocol_job_blocks_legacy_readmission(database, status):
    manual()
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        job.protocol_version = "b07-v1"
        job.status = status
        session.commit()
    with pytest.raises(import_jobs.ActiveImportConflict):
        manual()
    assert counts(database) == (1, 0)


@pytest.mark.parametrize("method,kwargs", [
    ("update_stage", {"stage": "unsafe"}),
    ("merge_summary", {"summary_json": {"unsafe": True}}),
    ("mark_paused", {}), ("mark_resumed", {}),
    ("mark_succeeded", {"imported_count": 1}),
    ("mark_failed", {"error_message": "unsafe", "stage": "unsafe", "failure_category": "unsafe"}),
    ("mark_interrupted_offline", {"older_than": datetime.now(timezone.utc),
                                  "expected_snapshot": "unsafe", "workers_stopped": True}),
])
def test_legacy_mutators_refuse_new_protocol_metadata(database, method, kwargs):
    queued = manual()
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        job.protocol_version = "b07-v1"
        session.commit()
        with pytest.raises(ValueError, match="Legacy executor"):
            getattr(ImportJobRepository(session), method)(queued["job_id"], **kwargs)
        assert job.status == "queued" and job.summary_json.get("stage") == "queued"


def test_webhook_replays_original_snapshot_after_completion_and_binding_change(database):
    first = import_jobs.handle_github_webhook(**delivery())
    snapshot = {key: value for key, value in first.items() if key != "queued_job"}
    with Session(database) as session:
        job = session.scalar(select(ImportJob))
        job.status = "succeeded"
        workspace = session.scalar(select(Workspace))
        workspace.slug = "renamed-workspace"
        workspace.access_source_type = "public"
        session.delete(session.scalar(select(GitHubAppInstallation)))
        session.commit()
    assert import_jobs.handle_github_webhook(**delivery()) == snapshot
    assert counts(database) == (1, 1)


@pytest.mark.parametrize("legacy_instruction", [False, True])
def test_webhook_api_redelivery_schedules_only_once(database, monkeypatch, legacy_instruction):
    scheduled = []
    monkeypatch.setattr("app.api.imports.run_github_import", lambda **kwargs: scheduled.append(kwargs))
    request = delivery()
    headers = {"X-GitHub-Event": request["event_name"], "X-GitHub-Delivery": request["delivery_id"],
               "X-Hub-Signature-256": request["signature"]}
    client = TestClient(create_app())
    first = client.post("/imports/github/webhook", content=request["body"], headers=headers)
    if legacy_instruction:
        with Session(database) as session:
            receipt = session.scalar(select(GitHubWebhookDelivery))
            receipt.response_json = {**receipt.response_json, "queued_job": {"job_id": "never-replay"}}
            session.commit()
    second = client.post("/imports/github/webhook", content=request["body"], headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert len(scheduled) == 1


@pytest.mark.parametrize("kwargs", [{"event_name": "issues"}, {"action": "closed"}])
def test_webhook_conflicting_event_or_digest_cannot_rewrite_receipt(database, kwargs):
    first = import_jobs.handle_github_webhook(**delivery())
    with pytest.raises(ValueError, match="conflicts"):
        import_jobs.handle_github_webhook(**delivery(**kwargs))
    replay = import_jobs.handle_github_webhook(**delivery())
    assert replay["job_id"] == first["job_id"]
    assert counts(database) == (1, 1)


@pytest.mark.parametrize("value", [None, "", " padded", "padded ", "a b", "a\nb", "非ASCII", "x" * 256])
def test_invalid_delivery_ids_create_nothing(database, value):
    with pytest.raises(ValueError, match="delivery ID"):
        import_jobs.handle_github_webhook(**delivery(delivery_id=value))
    assert counts(database) == (0, 0)


def test_signature_is_verified_even_for_recorded_delivery(database):
    import_jobs.handle_github_webhook(**delivery())
    invalid = {**delivery(), "signature": "sha256=invalid"}
    with pytest.raises(ValueError, match="signature"):
        import_jobs.handle_github_webhook(**invalid)
    assert counts(database) == (1, 1)


def test_verified_event_without_installation_is_ignored_without_invented_receipt(database):
    body = b'{}'
    signature = "sha256=" + hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()
    result = import_jobs.handle_github_webhook(event_name="ping", delivery_id="no-installation", body=body, signature=signature)
    assert result["reason"] == "missing_installation_or_repo"
    assert counts(database) == (0, 0)


@pytest.mark.parametrize("event_name,repo,reason", [
    ("ping", "org/repo", "unsupported_event"), ("push", "org/missing", "unresolved_workspace"),
])
def test_ignored_valid_installation_outcomes_are_recorded(database, event_name, repo, reason):
    request = delivery(event_name=event_name, repo=repo)
    first = import_jobs.handle_github_webhook(**request)
    assert first["reason"] == reason
    assert import_jobs.handle_github_webhook(**request) == first
    assert counts(database) == (0, 1)


@pytest.mark.parametrize("active", [False, True])
def test_ignored_webhook_outcome_is_permanent_and_recorded(database, active):
    if active:
        manual()
    else:
        quarantine(database)
    first = import_jobs.handle_github_webhook(**delivery())
    assert first["status"] == "ignored"
    assert first["reason"] == ("active_sync_exists" if active else "import_history_quarantined")
    with Session(database) as session:
        if active:
            session.scalar(select(ImportJob)).status = "succeeded"
        else:
            session.delete(session.scalar(select(ImportHistoryQuarantine)))
        session.commit()
    assert import_jobs.handle_github_webhook(**delivery()) == first
    assert counts(database) == (int(active), 1)


def test_publication_failure_rolls_back_job_and_receipt(database):
    def reject_receipt(mapper, connection, target):
        raise RuntimeError("Synthetic receipt failure")
    event.listen(GitHubWebhookDelivery, "before_insert", reject_receipt)
    try:
        with pytest.raises(RuntimeError, match="receipt failure"):
            import_jobs.handle_github_webhook(**delivery())
    finally:
        event.remove(GitHubWebhookDelivery, "before_insert", reject_receipt)
    assert counts(database) == (0, 0)
    assert "queued_job" in import_jobs.handle_github_webhook(**delivery())


@pytest.mark.parametrize("webhook", [False, True])
def test_quarantine_created_during_preflight_is_checked_again(database, monkeypatch, webhook):
    monkeypatch.setattr(import_jobs, "_preflight_repository_access", lambda **kwargs: quarantine(database))
    if webhook:
        result = import_jobs.handle_github_webhook(**delivery())
        assert result["reason"] == "import_history_quarantined"
        assert "queued_job" not in result
        assert counts(database) == (0, 1)
    else:
        with pytest.raises(ImportHistoryQuarantined):
            manual()
        assert counts(database) == (0, 0)


@pytest.mark.parametrize("explicit", [False, True])
def test_manual_binding_change_during_preflight_aborts_admission(database, monkeypatch, explicit):
    def change_binding(**kwargs):
        with Session(database) as session:
            workspace = session.scalar(select(Workspace))
            workspace.access_source_type = "public"
            workspace.access_source_ref = None
            session.commit()
    monkeypatch.setattr(import_jobs, "_preflight_repository_access", change_binding)
    with pytest.raises(ValueError, match="binding changed"):
        manual(**({"access_source_type": "github_app_installation", "access_source_ref": "12345"} if explicit else {}))
    assert counts(database) == (0, 0)


def test_webhook_does_not_admit_without_preflight_when_active_job_finishes(database, monkeypatch):
    manual()
    begin = import_jobs.begin_admission
    def finish_then_begin(session):
        with Session(database) as writer:
            writer.scalar(select(ImportJob)).status = "succeeded"
            writer.commit()
        begin(session)
    monkeypatch.setattr(import_jobs, "begin_admission", finish_then_begin)
    with pytest.raises(ValueError, match="changed during preflight"):
        import_jobs.handle_github_webhook(**delivery())
    assert counts(database) == (1, 0)
    monkeypatch.setattr(import_jobs, "begin_admission", begin)
    assert "queued_job" in import_jobs.handle_github_webhook(**delivery())


def test_existing_receipt_without_snapshot_requires_reconciliation(database):
    request = delivery()
    with Session(database) as session:
        session.add(GitHubWebhookDelivery(
            installation_id="12345", delivery_id="delivery-1", event_name="push", owner_scope="local-default",
            payload_sha256=hashlib.sha256(request["body"]).hexdigest(), disposition="ignored",
        ))
        session.commit()
    with pytest.raises(ValueError, match="reconciliation"):
        import_jobs.handle_github_webhook(**request)
    assert counts(database) == (0, 1)


@pytest.mark.parametrize("payload", [[], {"installation": [1]}, {"repository": [1]}, {"action": [1]}])
def test_malformed_signed_payload_returns_api_error_without_writes(database, payload):
    body = json.dumps(payload).encode()
    signature = "sha256=" + hmac.new(b"synthetic-webhook-secret", body, hashlib.sha256).hexdigest()
    response = TestClient(create_app()).post("/imports/github/webhook", content=body, headers={
        "X-GitHub-Event": "push", "X-GitHub-Delivery": "invalid-payload", "X-Hub-Signature-256": signature,
    })
    assert response.status_code == 400
    assert counts(database) == (0, 0)


@pytest.mark.parametrize("repo", ["https://github.com/org/repo/extra", "org//repo", "https://github.com/org/repo?alias=1"])
def test_ambiguous_repository_cannot_enqueue(database, repo):
    with pytest.raises(ValueError, match="unambiguous"):
        import_jobs.queue_github_import(workspace_slug=None, repo=repo)
    assert counts(database) == (0, 0)


def test_ambiguous_legacy_workspace_case_aliases_fail_closed(database):
    with Session(database) as session:
        session.add(Workspace(slug="legacy-duplicate", name="Alias", owner_scope="local-default",
                              repo_identity="ORG/REPO", repo_url="https://github.com/ORG/REPO"))
        session.commit()
    with pytest.raises(ValueError, match="multiple workspaces"):
        manual()
    assert counts(database) == (0, 0)


def test_canonical_admission_preserves_legacy_token_and_success_lookup(database):
    with Session(database) as session:
        workspace = session.scalar(select(Workspace))
        workspace.repo_identity = "ORG/REPO"
        workspace.repo_url = "https://github.com/ORG/REPO"
        workspace.access_source_type = "github_token"
        workspace.access_source_ref = "legacy-source"
        GitHubTokenAccessSourceRepository(session).upsert(
            owner_scope="local-default", source_ref="legacy-source", display_label="Synthetic legacy source",
            repo_identity="ORG/REPO", token_secret="synthetic-token", authorization_status="authorized",
            last_error=None, validated_at=datetime.now(timezone.utc),
        )
        session.add(ImportJob(job_id="legacy-success", workspace_id=workspace.id, repo="ORG/REPO",
                              mode="full", status="succeeded", imported_count=0))
        session.commit()
    queued = manual(mode="since_last_sync")
    with Session(database) as session:
        workspace = session.scalar(select(Workspace))
        assert workspace.access_source_type == "github_token"
        assert workspace.access_source_ref == "legacy-source"
        source = GitHubTokenAccessSourceRepository(session).get_by_owner_scope_and_repo_identity(
            owner_scope="local-default", repo_identity="org/repo")
        assert GitHubTokenAccessSourceRepository(session).read_token(source) == "synthetic-token"
        assert ImportJobRepository(session).latest_success_for_repo(workspace.id, queued["repo"]).job_id == "legacy-success"


@pytest.mark.parametrize("kind", ["manual", "manual-new", "webhook", "mixed", "distinct-webhooks"])
def test_concurrent_admission_serializes_database_effects(database, monkeypatch, kind):
    barrier = Barrier(2)
    monkeypatch.setattr(import_jobs, "_preflight_repository_access", lambda **kwargs: barrier.wait(timeout=10))
    def invoke(index):
        try:
            if kind == "manual-new":
                return import_jobs.queue_github_import(workspace_slug=None, repo="org/new-repo")
            if kind == "manual" or (kind == "mixed" and index == 0):
                return manual()
            return import_jobs.handle_github_webhook(**delivery(delivery_id=f"delivery-{index}" if kind == "distinct-webhooks" else "delivery-1"))
        except import_jobs.ActiveImportConflict:
            return {"status": "conflict"}
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(invoke, [0, 1]))
    assert counts(database) == (1, 0 if kind.startswith("manual") else 2 if kind == "distinct-webhooks" else 1)
    if kind == "webhook":
        assert sum("queued_job" in result for result in results) == 1
        assert results[0]["job_id"] == results[1]["job_id"]
    else:
        assert sum(result["status"] == "queued" for result in results) == 1


def test_webhook_response_migration_preserves_legacy_receipts_and_downgrades(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'response-migration.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "0014_b07_d1b_quarantine")
    engine = create_engine(url)
    from sqlalchemy import text
    with engine.begin() as connection:
        connection.execute(text("INSERT INTO github_webhook_deliveries "
                                "(installation_id,delivery_id,owner_scope,event_name,payload_sha256,disposition) "
                                "VALUES ('12345','old','local-default','push',:digest,'ignored')"), {"digest": "0" * 64})
    command.upgrade(cfg, "head")
    with Session(engine) as session:
        receipt = session.scalar(select(GitHubWebhookDelivery))
        assert receipt.response_json is None
        with pytest.raises(ValueError, match="reconciliation"):
            import_jobs._replay_webhook_delivery(receipt, digest="0" * 64, event_name="push")
    command.downgrade(cfg, "0014_b07_d1b_quarantine")
    with engine.connect() as connection:
        assert "response_json" not in {column["name"] for column in inspect(connection).get_columns("github_webhook_deliveries")}
        assert connection.scalar(text("SELECT count(*) FROM github_webhook_deliveries")) == 1
    engine.dispose()
