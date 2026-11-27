"""Run only against a fresh, explicitly supplied synthetic PostgreSQL CI DB."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
from threading import Barrier

from alembic import command
from alembic.config import Config
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import Session

from app.db.models import GitHubAppInstallation, GitHubWebhookDelivery, ImportHistoryQuarantine, ImportJob, Workspace
from app.jobs import import_jobs
from app.repositories.import_admission import ImportHistoryQuarantined, begin_admission, lock_owner_admission


def test_pg17_admission_concurrency_quarantine_replay_and_rollback(monkeypatch):
    url = os.getenv("DECISIONATLAS_ADMISSION_PG17_CI_URL", "")
    if not url.startswith("postgresql+psycopg://"):
        pytest.skip("Admission PostgreSQL test requires a fresh isolated CI database URL")
    engine = create_engine(url)
    with engine.connect() as connection:
        assert int(connection.scalar(text("SHOW server_version_num"))) >= 170000
        assert not inspect(connection).has_table("alembic_version"), "Refuse an existing database"
        assert not inspect(connection).has_table("workspaces"), "Refuse existing application data"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("GITHUB_APP_WEBHOOK_SECRET", "synthetic-pg-secret")
    config = Config("alembic.ini")
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")
    with Session(engine) as session:
        session.add_all([
            Workspace(slug="github-org-repo", name="Synthetic PG", owner_scope="local-default",
                      repo_identity="org/repo", repo_url="https://github.com/org/repo",
                      access_source_type="github_app_installation", access_source_ref="12345"),
            GitHubAppInstallation(owner_scope="local-default", installation_id="12345"),
        ])
        session.commit()
    # Admission must override a deployment's repeatable-read default; a
    # waiting advisory-lock statement otherwise keeps a stale snapshot.
    admission_engine = create_engine(url, isolation_level="REPEATABLE READ")
    monkeypatch.setattr(import_jobs, "get_db_session", lambda: Session(admission_engine, expire_on_commit=False))
    body = json.dumps({"installation": {"id": 12345}, "repository": {"full_name": "Org/Repo"}}).encode()
    signature = "sha256=" + hmac.new(b"synthetic-pg-secret", body, hashlib.sha256).hexdigest()

    def webhook(delivery_id):
        return import_jobs.handle_github_webhook(event_name="push", delivery_id=delivery_id, body=body, signature=signature)

    for kind in ("manual", "webhook", "mixed", "distinct-webhooks"):
        gate = Barrier(2, timeout=15)
        monkeypatch.setattr(import_jobs, "_preflight_repository_access", lambda **kwargs: gate.wait())
        def invoke(index):
            try:
                if kind == "manual" or (kind == "mixed" and index == 0):
                    return import_jobs.queue_github_import(workspace_slug=None, repo="org/repo")
                return webhook(f"pg-{kind}-{index if kind == 'distinct-webhooks' else 0}")
            except import_jobs.ActiveImportConflict:
                return {"status": "conflict"}
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(invoke, [0, 1]))
        with Session(engine) as session:
            jobs = list(session.scalars(select(ImportJob)))
            receipts = list(session.scalars(select(GitHubWebhookDelivery)))
            assert len(jobs) == 1
            assert len(receipts) == (0 if kind == "manual" else 2 if kind == "distinct-webhooks" else 1)
            if kind == "webhook":
                assert results[0]["job_id"] == results[1]["job_id"]
                assert sum("queued_job" in result for result in results) == 1
                original = dict(receipts[0].response_json)
                jobs[0].status = "succeeded"
                session.commit()
                assert webhook("pg-webhook-0") == original
        # Test-only cleanup after all concurrent requests have joined.
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM github_webhook_deliveries"))
            connection.execute(text("DELETE FROM import_jobs"))

    monkeypatch.setattr(import_jobs, "_preflight_repository_access", lambda **kwargs: None)
    with Session(engine) as session:
        begin_admission(session)
        lock_owner_admission(session, "local-default")
        session.add(ImportHistoryQuarantine(owner_scope="local-default", scope_kind="owner_scope",
                                           reason_code="synthetic_legacy_history"))
        session.commit()
    with pytest.raises(ImportHistoryQuarantined):
        import_jobs.queue_github_import(workspace_slug=None, repo="https://github.com/ORG/REPO.git")
    ignored = webhook("pg-quarantine")
    assert ignored["reason"] == "import_history_quarantined"
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM import_history_quarantines"))
    assert webhook("pg-quarantine") == ignored
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM import_jobs")) == 0

    def reject_receipt(mapper, connection, target):
        raise RuntimeError("Synthetic PG receipt failure")
    event.listen(GitHubWebhookDelivery, "before_insert", reject_receipt)
    try:
        with pytest.raises(RuntimeError, match="receipt failure"):
            webhook("pg-rollback")
    finally:
        event.remove(GitHubWebhookDelivery, "before_insert", reject_receipt)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM import_jobs")) == 0
        assert connection.scalar(text("SELECT count(*) FROM github_webhook_deliveries WHERE delivery_id='pg-rollback'")) == 0
    assert "queued_job" in webhook("pg-rollback")
    admission_engine.dispose()
    engine.dispose()
