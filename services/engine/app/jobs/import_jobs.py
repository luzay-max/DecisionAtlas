from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import httpx
from sqlalchemy import select

from app.config import get_settings
from app.db.models import GitHubAppInstallation, GitHubWebhookDelivery
from app.db.session import get_db_session
from app.extractor.pipeline import CandidateExtractionPipeline, ExtractionRunStats
from app.ingest.github_client import GitHubClient, GitHubIncompleteCoverageError, GitHubNetworkError
from app.ingest.github_importer import GitHubImporter
from app.indexing.index_artifact import index_artifact
from app.llm.base import ProviderConfigurationError, ProviderRateLimitError, ProviderRequestError, ProviderResponseError, ProviderTimeoutError
from app.llm.provider_factory import build_runtime_providers
from app.observability.logging import build_log_context, get_logger
from app.outcomes.real_workspaces import summarize_imported_evidence
from app.repository_access import (
    access_source_label as build_access_source_label,
    access_source_mode,
    access_source_provider,
    access_source_summary,
)
from app.repositories.artifacts import ArtifactRepository
from app.repositories.decisions import DecisionRepository
from app.repositories.github_installations import GitHubAppInstallationRepository
from app.repositories.github_token_access_sources import GitHubTokenAccessSourceRepository
from app.repositories.import_jobs import ImportJobRepository
from app.repositories.import_admission import (
    ImportAdmissionChanged,
    ImportHistoryQuarantined,
    begin_admission,
    ensure_not_quarantined,
    lock_admission_key,
    lock_owner_admission,
    validate_workspace_identity,
)
from app.repository_identity import canonical_github_repository
from app.repositories.source_refs import SourceRefRepository
from app.repositories.workspaces import WorkspaceRepository
from app.security.github_tokens import CredentialProtectionError, active_key_id


DEFAULT_OWNER_SCOPE = "local-default"
QUALIFYING_WEBHOOK_EVENTS = {"push", "pull_request", "issues"}
PRIVATE_ACCESS_AUTH_DETAIL = "GitHub token is unauthorized, expired, revoked, or lacks access to this repository."
PRIVATE_ACCESS_NOT_FOUND_DETAIL = "Repository was not found for the selected private access source."
PRIVATE_ACCESS_NETWORK_DETAIL = "GitHub provider or network failure while validating private repository access."

# Overlap provides a bounded retry window for equal-second timestamps and
# changes during the previous import. It is NOT a substitute for per-stream
# cursors or immutable source revisions (F05/F06 follow-up design).
INCREMENTAL_SYNC_OVERLAP = timedelta(minutes=5)


class RepositoryAccessError(ValueError):
    def __init__(self, message: str, *, failure_category: str) -> None:
        super().__init__(message)
        self.failure_category = failure_category


class ActiveImportConflict(ValueError):
    def __init__(self, *, active_job: dict[str, object | None]) -> None:
        super().__init__("An import is already queued or running for this workspace.")
        self.active_job = active_job


def queue_github_import(
    *,
    workspace_slug: str | None,
    repo: str,
    mode: str = "full",
    owner_scope: str | None = None,
    access_source_type: str | None = None,
    access_source_ref: str | None = None,
    sync_origin: str | None = None,
    trigger_event: str | None = None,
    trigger_delivery_id: str | None = None,
) -> dict[str, int | str | None]:
    session = get_db_session()
    try:
        repo_ref, repo_url = _normalize_repo(repo)
        effective_owner_scope = _owner_scope(owner_scope)
        ensure_not_quarantined(session, owner_scope=effective_owner_scope, repo=repo_ref)
        resolved_access_source_type, resolved_access_source_ref = _default_access_source_for_repo(
            session=session,
            owner_scope=effective_owner_scope,
            repo_ref=repo_ref,
            access_source_type=access_source_type,
            access_source_ref=access_source_ref,
        )
        workspaces = WorkspaceRepository(session)
        workspace = _preview_import_workspace(
            workspaces=workspaces,
            workspace_slug=workspace_slug,
            owner_scope=effective_owner_scope,
            repo_ref=repo_ref,
            repo_url=repo_url,
            access_source_type=resolved_access_source_type,
            access_source_ref=resolved_access_source_ref,
        )
        if mode not in {"full", "since_last_sync"}:
            raise ValueError(f"Unsupported import mode: {mode}")
        try:
            _preflight_repository_access(
                session=session,
                repo_ref=repo_ref,
                owner_scope=workspace.owner_scope,
                access_source_type=workspace.access_source_type,
                access_source_ref=workspace.access_source_ref,
            )
        except RepositoryAccessError:
            if workspace.access_source_type == "github_token":
                session.commit()
            raise
        validate_workspace_identity(workspace, owner_scope=effective_owner_scope, repo=repo_ref)
        validated_source = (workspace.access_source_type, workspace.access_source_ref)
        binding_snapshot = workspace.binding_snapshot
        # Only access-validation bookkeeping can be dirty here. Workspace
        # binding/creation belongs to the following admission transaction.
        session.commit()
        begin_admission(session)
        lock_owner_admission(session, effective_owner_scope)
        ensure_not_quarantined(session, owner_scope=effective_owner_scope, repo=repo_ref)
        current = _preview_import_workspace(
            workspaces=WorkspaceRepository(session), workspace_slug=workspace_slug,
            owner_scope=effective_owner_scope, repo_ref=repo_ref, repo_url=repo_url,
            access_source_type=resolved_access_source_type,
            access_source_ref=resolved_access_source_ref, lock=True,
        )
        if binding_snapshot is not None and binding_snapshot != current.binding_snapshot:
            raise ImportAdmissionChanged("Repository access binding changed during preflight; retry admission")
        workspace = _resolve_workspace(
            workspaces=WorkspaceRepository(session), workspace_slug=workspace_slug,
            owner_scope=effective_owner_scope, repo_ref=repo_ref, repo_url=repo_url,
            access_source_type=resolved_access_source_type,
            access_source_ref=resolved_access_source_ref,
        )
        _lock_validated_workspace(session, workspace, owner_scope=effective_owner_scope,
                                  repo=repo_ref, validated_source=validated_source)
        job = _create_admitted_job(
            session, workspace=workspace, repo=repo_ref, mode=mode,
            sync_origin=sync_origin, trigger_event=trigger_event,
            trigger_delivery_id=trigger_delivery_id,
        )
        response = serialize_import_job(session=session, job=job)
        session.commit()
        return response
    finally:
        session.close()


def _lock_validated_workspace(session, workspace, *, owner_scope, repo, validated_source) -> None:
    session.refresh(workspace, with_for_update=True)
    validate_workspace_identity(workspace, owner_scope=owner_scope, repo=repo)
    if (workspace.access_source_type, workspace.access_source_ref) != validated_source:
        raise ImportAdmissionChanged("Repository access binding changed during preflight; retry admission")


def _preview_import_workspace(*, workspaces, workspace_slug, owner_scope, repo_ref,
                              repo_url, access_source_type, access_source_ref, lock=False):
    """Resolve preflight access without creating or binding workspace rows."""
    existing = (
        workspaces.get_by_slug(workspace_slug) if workspace_slug else
        workspaces.get_by_repo_identity(owner_scope=owner_scope, repo_identity=repo_ref)
        or workspaces.get_by_slug(_workspace_slug(repo_ref, owner_scope=owner_scope))
    )
    if workspace_slug and existing is None:
        raise ValueError(f"Workspace not found: {workspace_slug}")
    if existing is not None and lock:
        workspaces.session.refresh(existing, with_for_update=True)
    if existing is not None:
        validate_workspace_identity(existing, owner_scope=owner_scope, repo=repo_ref)
    return SimpleNamespace(
        owner_scope=owner_scope,
        access_source_type=access_source_type or (existing.access_source_type if existing else "public"),
        access_source_ref=access_source_ref or (existing.access_source_ref if existing else None),
        repo_identity=repo_ref, repo_url=repo_url,
        binding_snapshot=(existing.id, existing.owner_scope, existing.repo_identity, existing.repo_url,
                          existing.access_source_type, existing.access_source_ref) if existing else None,
    )


def _create_admitted_job(session, *, workspace, repo, mode, sync_origin=None,
                         trigger_event=None, trigger_delivery_id=None):
    ensure_not_quarantined(session, owner_scope=workspace.owner_scope, repo=repo)
    jobs = ImportJobRepository(session)
    active_job = jobs.latest_active_for_workspace(workspace.id)
    if active_job is not None:
        raise ActiveImportConflict(active_job=serialize_import_job(session=session, job=active_job))
    return jobs.create(
        job_id=str(uuid4()), workspace_id=workspace.id, repo=repo, mode=mode,
        sync_origin=sync_origin or _default_sync_origin(mode=mode, access_source_type=workspace.access_source_type),
        trigger_event=trigger_event, trigger_delivery_id=trigger_delivery_id,
    )


def run_github_import(*, job_id: str, workspace_slug: str, repo: str, mode: str = "full") -> dict[str, int | str | None]:
    settings = get_settings()
    session = get_db_session()
    logger = get_logger()
    current_stage = "queued"
    try:
        workspace = WorkspaceRepository(session).get_by_slug(workspace_slug)
        if workspace is None:
            raise ValueError(f"Workspace not found: {workspace_slug}")

        jobs = ImportJobRepository(session)
        current_stage = "importing_artifacts"
        job = jobs.get_by_job_id(job_id)
        if job is None:
            raise ValueError(f"Import job not found: {job_id}")

        if job.protocol_version != "legacy":
            # New-protocol execution requires fenced domain writes and cutover.
            return serialize_import_job(session=session, job=job)

        # A queued job may be paused before FastAPI starts its background
        # task. Wait without holding a DB transaction. A concurrent second
        # worker must not restart or fail an already-claimed/terminal job.
        while True:
            session.refresh(job)
            if job.protocol_version != "legacy":
                return serialize_import_job(session=session, job=job)
            if job.status == "paused" and job.started_at is None:
                session.rollback()
                time.sleep(0.2)
                continue
            if job.status != "queued":
                return serialize_import_job(session=session, job=job)
            # Admission only: no claim lease or recovery is enabled here.
            owner_scope = workspace.owner_scope
            session.rollback()
            begin_admission(session)
            lock_owner_admission(session, owner_scope)
            session.refresh(workspace, with_for_update=True)
            session.refresh(job, with_for_update=True)
            validate_workspace_identity(workspace, owner_scope=owner_scope, repo=repo)
            if job.workspace_id != workspace.id or canonical_github_repository(job.repo) != canonical_github_repository(repo):
                raise ValueError("Import job does not match the requested workspace/repository")
            if job.status != "queued":
                session.rollback()
                continue
            ensure_not_quarantined(session, owner_scope=owner_scope, repo=repo)
            try:
                jobs.mark_running(job_id, stage=current_stage)
            except ValueError:
                # State changed during the conditional UPDATE; re-check.
                session.rollback()
                session.refresh(job)
                if job.status == "paused" and job.started_at is None:
                    continue
                return serialize_import_job(session=session, job=job)
            session.commit()
            break

        since = None
        if mode == "since_last_sync":
            last_success = jobs.latest_success_for_repo(workspace.id, repo)
            if last_success is not None and last_success.job_id != job_id:
                # Use the preceding import's *start*, not its completion:
                # updates made during its extract/index phases were not
                # necessarily visible to GitHub listing calls performed earlier.
                since = _incremental_since_for_success(last_success)

        if mode == "since_last_sync":
            jobs.update_stage(
                job_id,
                stage=current_stage,
                summary_json={
                    "sync_window": {
                        "source_since": since.isoformat() if since is not None else None,
                        "basis": "last_success_started_at_with_overlap" if since else "full_initial_scan",
                        "overlap_seconds": int(INCREMENTAL_SYNC_OVERLAP.total_seconds()) if since else 0,
                    }
                },
            )
            # Safe before importer begins writing artifacts; if import fails,
            # the failure record retains the requested source window.
            session.commit()

        importer = GitHubImporter(
            session,
            GitHubClient(
                token=_token_for_workspace(session=session, workspace=workspace, settings=settings),
                max_pages=settings.github_import_max_pages,
            ),
        )
        runtime = build_runtime_providers(settings)
        logger.info(
            "github import started",
            extra=build_log_context(job_id=job_id, workspace_id=workspace.id),
        )
        
        last_progress_time = monotonic()
        def on_progress(count: int):
            nonlocal last_progress_time

            if count == 0:
                # GitHubImporter calls this AFTER prefetch and BEFORE its
                # first Artifact upsert. It is safe to release our read
                # transaction and wait for an admin resume here.
                _wait_for_import_safe_checkpoint(session=session, job_id=job_id)
                return

            # Never wait for resume while an Artifact INSERT/UPDATE is
            # uncommitted. SQLite will block the admin's resume write until
            # this transaction completes. Pause takes effect at the next
            # transaction-free checkpoint, not at each row's progress event.
            # Committing here would persist partially imported Artifacts.
            now = monotonic()
            if now - last_progress_time > 1.0:
                jobs.update_stage(job_id, stage=current_stage, summary_json={"imported_count": count})
                last_progress_time = monotonic()

        import_result = importer.import_repo(
            workspace_slug=workspace_slug,
            repo=repo,
            mode=mode,
            since=since,
            progress_callback=on_progress,
        )
        current_stage = "indexing_artifacts"
        jobs.update_stage(
            job_id,
            stage=current_stage,
            summary_json={
                "artifact_counts": import_result.artifact_counts,
                "document_summary": {
                    "selected": import_result.selected_document_count,
                    "imported": import_result.imported_document_count,
                    "skipped": import_result.skipped_document_counts,
                    "categories": import_result.selected_document_categories,
                },
            },
        )
        session.commit()
        # A pause requested while sources were being written is durable only
        # after the batch commits. Acknowledge it before indexing begins.
        _wait_for_import_safe_checkpoint(session=session, job_id=job_id)

        artifacts = ArtifactRepository(session).list_by_workspace(workspace.id)
        for artifact in artifacts:
            index_artifact(
                session=session,
                artifact_id=artifact.id,
                content=artifact.content,
                embedder=runtime.embedder,
            )
        current_stage = "extracting_decisions"
        jobs.update_stage(
            job_id,
            stage=current_stage,
            summary_json={
                "extraction_summary": {
                    "shortlisted_artifacts": 0,
                    "screened_artifacts": 0,
                    "screened_in_artifacts": 0,
                    "screened_out_artifacts": 0,
                    "full_extraction_requests": 0,
                    "completed_full_extractions": 0,
                    "recovery_extraction_attempts": 0,
                    "total_artifacts": 0,
                    "processed_artifacts": 0,
                    "created_candidates": 0,
                    "salvaged_candidates": 0,
                    "recovered_candidates": 0,
                    "thin_source_ref_decisions": 0,
                    "skipped_provider_400": 0,
                    "skipped_provider_timeout": 0,
                    "skipped_invalid_json": 0,
                    "selected_extraction_families": {},
                    "conversion_loss_reasons": {},
                    "elapsed_seconds": 0,
                    "estimated_remaining_seconds": None,
                    "average_full_extraction_latency_ms": None,
                    "current_artifact_title": None,
                    "current_phase": "screening",
                    "current_extraction_family": None,
                }
            },
        )
        session.commit()
        # Indexing must finish its transaction before waiting on an admin
        # pause. Extraction itself still needs separate mid-stage checkpoints.
        _wait_for_import_safe_checkpoint(session=session, job_id=job_id)

        extraction_pipeline = CandidateExtractionPipeline(session, runtime.extraction_provider)
        progress_reporter = _build_extraction_progress_reporter(job_id=job_id, session=session)
        created_candidates = extraction_pipeline.run(
            workspace_slug=workspace_slug,
            progress_callback=progress_reporter,
        )
        source_refs = SourceRefRepository(session)
        decisions_repo = DecisionRepository(session)
        workspace_artifacts = ArtifactRepository(session).list_by_workspace(workspace.id)
        workspace_decisions = decisions_repo.list_by_workspace(workspace.id)
        evidence_summary = summarize_imported_evidence(
            workspace_artifacts,
            workspace_decisions,
            {decision.id: source_refs.list_by_decision(decision.id) for decision in workspace_decisions},
        )
        decision_counts = DecisionRepository(session).counts_by_review_state(workspace.id)
        has_decision_signal = created_candidates > 0 or any(
            decision_counts.get(state, 0) > 0 for state in ("candidate", "accepted", "superseded")
        )
        completion_summary = {
            "artifact_counts": import_result.artifact_counts,
            "document_summary": {
                "selected": import_result.selected_document_count,
                "imported": import_result.imported_document_count,
                "skipped": import_result.skipped_document_counts,
                "categories": import_result.selected_document_categories,
            },
            "extraction_summary": extraction_pipeline.last_run_stats.to_summary(),
            "evidence_summary": evidence_summary,
            "outcome": "ok" if has_decision_signal else "insufficient_evidence",
        }
        # CandidateExtractionPipeline.run() has committed its writes. Pause
        # requests arriving near completion must not be overwritten by a
        # stale ORM job object or a terminal status update.
        while True:
            _wait_for_import_safe_checkpoint(session=session, job_id=job_id)
            try:
                job = jobs.mark_succeeded(
                    job_id,
                    imported_count=import_result.imported_count,
                    summary_json=completion_summary,
                )
            except ValueError:
                session.rollback()
                current = jobs.get_by_job_id(job_id)
                if current is not None and current.status == "paused":
                    continue
                raise
            session.commit()
            break
        logger.info(
            "github import completed",
            extra=build_log_context(job_id=job_id, workspace_id=workspace.id),
        )
        return serialize_import_job(session=session, job=job)
    except ImportHistoryQuarantined:
        # Preserve the parked job and all legacy evidence for disposition.
        session.rollback()
        return serialize_import_job(session=session, job=jobs.get_by_job_id(job_id))
    except Exception as exc:
        session.rollback()
        jobs = ImportJobRepository(session)
        job = jobs.get_by_job_id(job_id)
        if job is not None:
            try:
                failed_job = jobs.mark_failed(
                    job_id,
                    error_message=str(exc),
                    stage=current_stage,
                    failure_category=_classify_failure(exc),
                )
            except ValueError:
                session.rollback()
                # Do not resurrect a terminal job with a stale worker error.
                existing = jobs.get_by_job_id(job_id)
                if existing is not None and existing.status in ("succeeded", "failed"):
                    return serialize_import_job(session=session, job=existing)
                raise
            session.commit()
            return serialize_import_job(session=session, job=failed_job)
        raise
    finally:
        session.close()


def get_import_job_status(job_id: str) -> dict[str, int | str | None]:
    session = get_db_session()
    try:
        job = ImportJobRepository(session).get_by_job_id(job_id)
        if job is None:
            raise ValueError(f"Import job not found: {job_id}")
        return serialize_import_job(session=session, job=job)
    finally:
        session.close()


def lookup_github_workspace(*, repo: str, owner_scope: str | None = None) -> dict[str, object | None]:
    session = get_db_session()
    try:
        repo_ref, repo_url = _normalize_repo(repo)
        effective_owner_scope = _owner_scope(owner_scope)
        workspace = WorkspaceRepository(session).get_by_repo_identity(owner_scope=effective_owner_scope, repo_identity=repo_ref)
        if workspace is None:
            token_source = GitHubTokenAccessSourceRepository(session).get_by_owner_scope_and_repo_identity(
                owner_scope=effective_owner_scope,
                repo_identity=repo_ref,
            )
            if token_source is not None:
                return {
                    "owner_scope": effective_owner_scope,
                    "repo": repo_ref,
                    "repo_url": repo_url,
                    "workspace_exists": False,
                    "workspace_slug": None,
                    "has_successful_import": False,
                    "can_incremental_sync": False,
                    "has_running_import": False,
                    "latest_import": None,
                    "active_import": None,
                    "latest_sync_origin": None,
                    "latest_sync_at": None,
                    "last_import_summary": None,
                    "provider": access_source_provider("github_token"),
                    "access_mode": access_source_mode("github_token"),
                    "access_source_type": "github_token",
                    "access_source_label": build_access_source_label(
                        access_source_type="github_token",
                        access_source_ref=token_source.source_ref,
                        display_label=token_source.display_label,
                    ),
                    "access_source_status": token_source.authorization_status,
                    "access_source_status_detail": token_source.last_error,
                    "access_requirement": None,
                    "access_requirement_detail": None,
                }
            try:
                _preflight_repository_access(
                    session=session,
                    repo_ref=repo_ref,
                    owner_scope=effective_owner_scope,
                    access_source_type="public",
                    access_source_ref=None,
                )
            except RepositoryAccessError as exc:
                return {
                    "owner_scope": effective_owner_scope,
                    "repo": repo_ref,
                    "repo_url": repo_url,
                    "workspace_exists": False,
                    "workspace_slug": None,
                    "has_successful_import": False,
                    "can_incremental_sync": False,
                    "has_running_import": False,
                    "latest_import": None,
                    "active_import": None,
                    "latest_sync_origin": None,
                    "latest_sync_at": None,
                    "last_import_summary": None,
                    "provider": access_source_provider("public"),
                    "access_mode": access_source_mode("public"),
                    "access_source_type": "public",
                    "access_source_label": "Public GitHub access",
                    "access_requirement": exc.failure_category,
                    "access_requirement_detail": str(exc),
                }
            return {
                "owner_scope": effective_owner_scope,
                "repo": repo_ref,
                "repo_url": repo_url,
                "workspace_exists": False,
                "workspace_slug": None,
                "has_successful_import": False,
                "can_incremental_sync": False,
                "has_running_import": False,
                "latest_import": None,
                "active_import": None,
                "latest_sync_origin": None,
                "latest_sync_at": None,
                "last_import_summary": None,
                "provider": access_source_provider("public"),
                "access_mode": access_source_mode("public"),
                "access_source_type": "public",
                "access_source_label": "Public GitHub access",
                "access_requirement": None,
                "access_requirement_detail": None,
            }

        jobs = ImportJobRepository(session)
        latest_job = jobs.latest_for_workspace(workspace.id)
        latest_success = jobs.latest_success_for_repo(workspace.id, repo_ref)
        latest_import = serialize_import_job(session=session, job=latest_job) if latest_job is not None else None
        has_running_import = latest_job is not None and latest_job.status in {"queued", "running"}
        active_import = latest_import if has_running_import else None
        source_summary = access_source_summary(
            session=session,
            owner_scope=workspace.owner_scope,
            access_source_type=workspace.access_source_type,
            access_source_ref=workspace.access_source_ref,
        )
        return {
            "owner_scope": workspace.owner_scope,
            "repo": repo_ref,
            "repo_url": repo_url,
            "workspace_exists": True,
            "workspace_slug": workspace.slug,
            "has_successful_import": latest_success is not None,
            "can_incremental_sync": latest_success is not None and not has_running_import,
            "has_running_import": has_running_import,
            "latest_import": latest_import,
            "active_import": active_import,
            "latest_sync_origin": _serialized_sync_origin(latest_import),
            "latest_sync_at": _serialized_sync_timestamp(latest_import),
            "last_import_summary": _serialized_import_summary(latest_import),
            "provider": source_summary["provider"],
            "access_mode": source_summary["access_mode"],
            "access_source_type": workspace.access_source_type,
            "access_source_label": source_summary["access_source_label"],
            "access_source_status": source_summary["access_source_status"],
            "access_source_status_detail": source_summary["access_source_status_detail"],
            "access_requirement": None,
            "access_requirement_detail": None,
        }
    finally:
        session.close()


def bind_github_app_installation(
    *,
    repo: str,
    installation_id: str,
    owner_scope: str | None = None,
    account_login: str | None = None,
    account_type: str | None = None,
    workspace_slug: str | None = None,
) -> dict[str, object | None]:
    session = get_db_session()
    try:
        effective_owner_scope = _owner_scope(owner_scope)
        repo_ref, repo_url = _normalize_repo(repo)
        GitHubAppInstallationRepository(session).upsert(
            owner_scope=effective_owner_scope,
            installation_id=installation_id,
            account_login=account_login,
            account_type=account_type,
        )
        workspace = _resolve_workspace(
            workspaces=WorkspaceRepository(session),
            workspace_slug=workspace_slug,
            owner_scope=effective_owner_scope,
            repo_ref=repo_ref,
            repo_url=repo_url,
            access_source_type="github_app_installation",
            access_source_ref=installation_id,
        )
        session.commit()
        jobs = ImportJobRepository(session)
        latest_job = jobs.latest_for_workspace(workspace.id)
        latest_success = jobs.latest_success_for_repo(workspace.id, repo_ref)
        has_running_import = latest_job is not None and latest_job.status in {"queued", "running"}
        latest_import = serialize_import_job(session=session, job=latest_job) if latest_job is not None else None
        return {
            "owner_scope": workspace.owner_scope,
            "repo": repo_ref,
            "repo_url": repo_url,
            "workspace_exists": True,
            "workspace_slug": workspace.slug,
            "has_successful_import": latest_success is not None,
            "can_incremental_sync": latest_success is not None and not has_running_import,
            "has_running_import": has_running_import,
            "latest_import": latest_import,
            "active_import": latest_import if has_running_import else None,
            "latest_sync_origin": _serialized_sync_origin(latest_import),
            "latest_sync_at": _serialized_sync_timestamp(latest_import),
            "last_import_summary": _serialized_import_summary(latest_import),
            "provider": access_source_provider(workspace.access_source_type),
            "access_mode": access_source_mode(workspace.access_source_type),
            "access_source_type": workspace.access_source_type,
            "access_source_label": build_access_source_label(
                access_source_type=workspace.access_source_type,
                access_source_ref=workspace.access_source_ref,
            ),
        }
    finally:
        session.close()


def bind_github_private_access_source(
    *,
    repo: str,
    token: str,
    owner_scope: str | None = None,
    source_ref: str | None = None,
    source_label: str | None = None,
    workspace_slug: str | None = None,
) -> dict[str, object | None]:
    # Refuse authorization flow before GitHub network access unless encryption is ready.
    try:
        active_key_id()
    except CredentialProtectionError as exc:
        raise RepositoryAccessError(str(exc), failure_category="credential_storage_unavailable") from exc
    session = get_db_session()
    try:
        effective_owner_scope = _owner_scope(owner_scope)
        repo_ref, repo_url = _normalize_repo(repo)
        validated_at = datetime.now(timezone.utc)
        try:
            metadata = GitHubClient(token=token, max_pages=get_settings().github_import_max_pages).get_repository_metadata(repo_ref)
        except (httpx.HTTPStatusError, GitHubNetworkError) as exc:
            category, _status, detail = _classify_private_access_validation_failure(exc, repo_ref=repo_ref)
            raise RepositoryAccessError(detail, failure_category=category) from exc

        source_key = (source_ref or repo_ref).strip()
        display_label = (source_label or repo_ref).strip()
        try:
            source_record = GitHubTokenAccessSourceRepository(session).upsert(
            owner_scope=effective_owner_scope,
            source_ref=source_key,
            display_label=display_label,
            repo_identity=repo_ref,
            token_secret=token,
            authorization_status="authorized",
            last_error=None,
            validated_at=validated_at,
            )
        except CredentialProtectionError as exc:
            raise RepositoryAccessError(str(exc), failure_category="credential_storage_unavailable") from exc
        workspace = _resolve_workspace(
            workspaces=WorkspaceRepository(session),
            workspace_slug=workspace_slug,
            owner_scope=effective_owner_scope,
            repo_ref=repo_ref,
            repo_url=repo_url,
            access_source_type="github_token",
            access_source_ref=source_record.source_ref,
        )
        session.commit()
        jobs = ImportJobRepository(session)
        latest_job = jobs.latest_for_workspace(workspace.id)
        latest_success = jobs.latest_success_for_repo(workspace.id, repo_ref)
        has_running_import = latest_job is not None and latest_job.status in {"queued", "running"}
        latest_import = serialize_import_job(session=session, job=latest_job) if latest_job is not None else None
        return {
            "owner_scope": workspace.owner_scope,
            "repo": repo_ref,
            "repo_url": repo_url,
            "repo_private": bool(metadata.get("private")),
            "workspace_exists": True,
            "workspace_slug": workspace.slug,
            "has_successful_import": latest_success is not None,
            "can_incremental_sync": latest_success is not None and not has_running_import,
            "has_running_import": has_running_import,
            "latest_import": latest_import,
            "active_import": latest_import if has_running_import else None,
            "latest_sync_origin": _serialized_sync_origin(latest_import),
            "latest_sync_at": _serialized_sync_timestamp(latest_import),
            "last_import_summary": _serialized_import_summary(latest_import),
            "provider": access_source_provider(workspace.access_source_type),
            "access_mode": access_source_mode(workspace.access_source_type),
            "access_source_type": workspace.access_source_type,
            "access_source_label": build_access_source_label(
                access_source_type=workspace.access_source_type,
                access_source_ref=workspace.access_source_ref,
                display_label=source_record.display_label,
            ),
            "access_source_status": source_record.authorization_status,
            "access_source_status_detail": source_record.last_error,
        }
    finally:
        session.close()


def handle_github_webhook(
    *,
    event_name: str,
    delivery_id: str | None,
    body: bytes,
    signature: str | None = None,
) -> dict[str, object | None]:
    settings = get_settings()
    _validate_webhook_signature(body=body, signature=signature, secret=settings.github_app_webhook_secret)
    if not _valid_webhook_header(delivery_id, limit=255):
        raise ValueError("A valid GitHub webhook delivery ID is required")
    if not _valid_webhook_header(event_name, limit=100):
        raise ValueError("Invalid GitHub webhook event")
    payload = json.loads(body.decode("utf-8") or "{}")
    if not isinstance(payload, dict):
        raise ValueError("GitHub webhook payload must be an object")
    installation_id = _extract_installation_id(payload)
    repo = _extract_repo_full_name(payload)
    action = payload.get("action")
    if action is not None and not isinstance(action, str):
        raise ValueError("GitHub webhook action must be a string")

    result: dict[str, object | None] = {
        "event": event_name,
        "delivery_id": delivery_id,
        "action": action,
        "repo": repo,
        "installation_id": installation_id,
        "status": "ignored",
    }
    if installation_id is None:
        result["reason"] = "missing_installation_or_repo"
        return result
    if not _valid_webhook_header(installation_id, limit=255):
        raise ValueError("Invalid GitHub webhook installation ID")

    session = get_db_session()
    digest = hashlib.sha256(body).hexdigest()
    preflight_validated = False
    try:
        previous = _find_webhook_delivery(session, installation_id, delivery_id)
        if previous is not None:
            return _replay_webhook_delivery(previous, digest=digest, event_name=event_name)
        owner_scope = _resolve_owner_scope_for_installation(session=session, installation_id=installation_id)
        repo_ref = _normalize_repo(repo)[0] if repo is not None else None
        workspace = _webhook_workspace(session, owner_scope, repo_ref, installation_id)
        # Avoid provider calls for already rejected admissions. Repeat these
        # checks after acquiring serialization; these reads are only preflight.
        if event_name in QUALIFYING_WEBHOOK_EVENTS and workspace is not None:
            try:
                ensure_not_quarantined(session, owner_scope=owner_scope, repo=repo_ref)
            except ImportHistoryQuarantined:
                pass
            else:
                if not ImportJobRepository(session).has_active_for_workspace(workspace.id):
                    _preflight_repository_access(
                        session=session, repo_ref=repo_ref, owner_scope=owner_scope,
                        access_source_type="github_app_installation", access_source_ref=installation_id,
                    )
                    preflight_validated = True
        session.rollback()
        begin_admission(session)
        lock_admission_key(session, f"installation:{installation_id}")
        previous = _find_webhook_delivery(session, installation_id, delivery_id)
        if previous is not None:
            return _replay_webhook_delivery(previous, digest=digest, event_name=event_name)
        installation = session.scalar(select(GitHubAppInstallation).where(
            GitHubAppInstallation.installation_id == installation_id,
        ).with_for_update())
        current_owner = installation.owner_scope if installation else None
        if current_owner != owner_scope:
            raise ImportAdmissionChanged("GitHub installation binding changed during preflight; retry admission")
        if owner_scope is not None:
            lock_owner_admission(session, owner_scope)
        workspace = _webhook_workspace(session, owner_scope, repo_ref, installation_id, lock=True)
        job = None
        queued_job = None
        if event_name not in QUALIFYING_WEBHOOK_EVENTS:
            result["reason"] = "unsupported_event"
        elif repo_ref is None:
            result["reason"] = "missing_installation_or_repo"
        elif owner_scope is None:
            result["reason"] = "unresolved_owner_scope"
        elif workspace is None:
            result.update(reason="unresolved_workspace", owner_scope=owner_scope)
        else:
            result.update(workspace_slug=workspace.slug, owner_scope=owner_scope)
            try:
                validate_workspace_identity(workspace, owner_scope=owner_scope, repo=repo_ref)
                ensure_not_quarantined(session, owner_scope=owner_scope, repo=repo_ref)
                if not preflight_validated and not ImportJobRepository(session).has_active_for_workspace(workspace.id):
                    raise ImportAdmissionChanged("Webhook admission changed during preflight; retry delivery")
                job = _create_admitted_job(
                    session, workspace=workspace, repo=repo_ref, mode="since_last_sync",
                    sync_origin="webhook", trigger_event=event_name, trigger_delivery_id=delivery_id,
                )
            except ImportHistoryQuarantined:
                result["reason"] = "import_history_quarantined"
            except ActiveImportConflict:
                result["reason"] = "active_sync_exists"
            else:
                queued_job = serialize_import_job(session=session, job=job)
                result.update(status="queued", job_id=job.job_id,
                              sync_origin=job.sync_origin, trigger_event=job.trigger_event)
        session.add(GitHubWebhookDelivery(
            installation_id=installation_id, delivery_id=delivery_id,
            owner_scope=owner_scope, event_name=event_name, payload_sha256=digest,
            disposition="queued" if job else str(result["reason"]),
            job_id=job.job_id if job else None, response_json=dict(result),
            processed_at=datetime.now(timezone.utc),
        ))
        session.commit()
        if queued_job is not None:
            return {**result, "queued_job": queued_job}
        return result
    finally:
        session.close()


def _valid_webhook_header(value: str | None, *, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and all(33 <= ord(char) <= 126 for char in value)


def _find_webhook_delivery(session, installation_id, delivery_id):
    return session.scalar(select(GitHubWebhookDelivery).where(
        GitHubWebhookDelivery.installation_id == installation_id,
        GitHubWebhookDelivery.delivery_id == delivery_id,
    ))


def _replay_webhook_delivery(delivery, *, digest, event_name):
    if delivery.payload_sha256 != digest or delivery.event_name != event_name:
        raise ValueError("GitHub webhook delivery identity conflicts with its recorded payload or event")
    if not isinstance(delivery.response_json, dict):
        raise ValueError("GitHub webhook delivery requires operator reconciliation: response snapshot missing")
    # Scheduling instructions are process-local and must never be replayed,
    # even if an imported/legacy response snapshot contains such a key.
    return {key: value for key, value in delivery.response_json.items() if key != "queued_job"}


def _webhook_workspace(session, owner_scope, repo_ref, installation_id, *, lock=False):
    if owner_scope is None or repo_ref is None:
        return None
    workspace = WorkspaceRepository(session).get_by_repo_identity(
        owner_scope=owner_scope, repo_identity=repo_ref,
    )
    if workspace is not None and lock:
        session.refresh(workspace, with_for_update=True)
    if workspace is not None and (
        workspace.access_source_type == "github_app_installation"
        and workspace.access_source_ref == installation_id
    ):
        return workspace
    return None


def serialize_import_job(*, session, job) -> dict[str, int | str | None]:
    workspace = WorkspaceRepository(session).get_by_id(job.workspace_id)
    return {
        "job_id": job.job_id,
        "workspace_slug": workspace.slug if workspace is not None else None,
        "repo": job.repo,
        "mode": job.mode,
        "status": job.status,
        "sync_origin": job.sync_origin,
        "trigger_event": job.trigger_event,
        "imported_count": job.imported_count,
        "summary": job.summary_json,
        "error_message": job.error_message,
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def _normalize_repo(repo: str) -> tuple[str, str]:
    repo_ref = canonical_github_repository(repo)
    if repo_ref is None:
        raise ValueError("Repository must use an unambiguous GitHub owner/repo identity")
    return repo_ref, f"https://github.com/{repo_ref}"


def _resolve_workspace(
    *,
    workspaces: WorkspaceRepository,
    workspace_slug: str | None,
    owner_scope: str,
    repo_ref: str,
    repo_url: str,
    access_source_type: str | None,
    access_source_ref: str | None,
):
    if workspace_slug:
        workspace = workspaces.get_by_slug(workspace_slug)
        if workspace is None:
            raise ValueError(f"Workspace not found: {workspace_slug}")
        workspaces.session.refresh(workspace, with_for_update=True)
        validate_workspace_identity(workspace, owner_scope=owner_scope, repo=repo_ref)
        return workspaces.bind_access_source(
            workspace,
            owner_scope=workspace.owner_scope or owner_scope,
            repo_identity=workspace.repo_identity or repo_ref,
            access_source_type=access_source_type or workspace.access_source_type or "public",
            access_source_ref=access_source_ref or workspace.access_source_ref,
        )

    existing = workspaces.get_by_repo_identity(owner_scope=owner_scope, repo_identity=repo_ref)
    if existing is not None:
        workspaces.session.refresh(existing, with_for_update=True)
        validate_workspace_identity(existing, owner_scope=owner_scope, repo=repo_ref)
        return workspaces.bind_access_source(
            existing,
            owner_scope=owner_scope,
            repo_identity=repo_ref,
            access_source_type=access_source_type or existing.access_source_type or "public",
            access_source_ref=access_source_ref or existing.access_source_ref,
        )

    slug = _workspace_slug(repo_ref, owner_scope=owner_scope)
    existing_by_slug = workspaces.get_by_slug(slug)
    if existing_by_slug is not None:
        workspaces.session.refresh(existing_by_slug, with_for_update=True)
        validate_workspace_identity(existing_by_slug, owner_scope=owner_scope, repo=repo_ref)
        return workspaces.bind_access_source(
            existing_by_slug,
            owner_scope=owner_scope,
            repo_identity=repo_ref,
            access_source_type=access_source_type or existing_by_slug.access_source_type or "public",
            access_source_ref=access_source_ref,
        )
    return workspaces.create(
        slug=slug,
        name=repo_ref,
        repo_url=repo_url,
        owner_scope=owner_scope,
        repo_identity=repo_ref,
        access_source_type=access_source_type or "public",
        access_source_ref=access_source_ref,
    )


def _default_access_source_for_repo(
    *,
    session,
    owner_scope: str,
    repo_ref: str,
    access_source_type: str | None,
    access_source_ref: str | None,
) -> tuple[str | None, str | None]:
    if access_source_type or access_source_ref:
        return access_source_type, access_source_ref
    token_source = GitHubTokenAccessSourceRepository(session).get_by_owner_scope_and_repo_identity(
        owner_scope=owner_scope,
        repo_identity=repo_ref,
    )
    if token_source is not None:
        return "github_token", token_source.source_ref
    return access_source_type, access_source_ref


def _workspace_slug(repo_ref: str, *, owner_scope: str) -> str:
    normalized = "".join(char.lower() if char.isalnum() else "-" for char in repo_ref)
    while "--" in normalized:
        normalized = normalized.replace("--", "-")
    if owner_scope == _owner_scope(None):
        return f"github-{normalized}".strip("-")[:120]
    scope_normalized = "".join(char.lower() if char.isalnum() else "-" for char in owner_scope)
    while "--" in scope_normalized:
        scope_normalized = scope_normalized.replace("--", "-")
    return f"github-{scope_normalized}-{normalized}".strip("-")[:120]


def _incremental_since_for_success(job) -> datetime:
    """Conservative inclusive lower bound for re-reading previous import work.

    SQLAlchemy/SQLite commonly return naive UTC timestamps. Normalize before
    subtracting the fixed overlap, and never use finished_at as a cursor.
    """
    start = job.started_at or job.created_at
    if start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)
    else:
        start = start.astimezone(timezone.utc)
    return start - INCREMENTAL_SYNC_OVERLAP


def _classify_failure(exc: Exception) -> str:
    if isinstance(exc, GitHubIncompleteCoverageError):
        return "incomplete_source_coverage"
    if isinstance(exc, RepositoryAccessError):
        return exc.failure_category
    if isinstance(exc, GitHubNetworkError):
        return "network_failure"
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if 400 <= status_code < 500:
            return "repository_access_failure"
    if isinstance(exc, (ProviderConfigurationError, ProviderTimeoutError, ProviderRateLimitError, ProviderRequestError, ProviderResponseError)):
        return "provider_failure"
    if "Workspace not found" in str(exc):
        return "workspace_not_found"
    if "owner/repo" in str(exc) or "public GitHub" in str(exc) or "Repository URL" in str(exc):
        return "invalid_repository"
    return "analysis_execution_failed"


def _owner_scope(owner_scope: str | None) -> str:
    settings = get_settings()
    return owner_scope or getattr(settings, "default_owner_scope", DEFAULT_OWNER_SCOPE)


def _default_sync_origin(*, mode: str, access_source_type: str | None) -> str:
    if access_source_type == "github_app_installation":
        return "installation_manual_incremental" if mode == "since_last_sync" else "installation_manual_full"
    if access_source_type == "github_token":
        return "private_manual_incremental" if mode == "since_last_sync" else "private_manual_full"
    return "manual_incremental" if mode == "since_last_sync" else "manual_full"


def _serialized_sync_origin(latest_import: dict | None) -> str | None:
    if not latest_import:
        return None
    origin = latest_import.get("sync_origin")
    return str(origin) if origin else None


def _serialized_sync_timestamp(latest_import: dict | None) -> str | None:
    if not latest_import:
        return None
    finished_at = latest_import.get("finished_at")
    started_at = latest_import.get("started_at")
    return str(finished_at or started_at) if finished_at or started_at else None


def _serialized_import_summary(latest_import: dict | None) -> dict | None:
    if not latest_import:
        return None
    summary = latest_import.get("summary")
    return summary if isinstance(summary, dict) else None


def _access_source_label(access_source_type: str, access_source_ref: str | None) -> str:
    return build_access_source_label(access_source_type=access_source_type, access_source_ref=access_source_ref)


def _extract_installation_id(payload: dict) -> str | None:
    installation = payload.get("installation") or {}
    if not isinstance(installation, dict):
        raise ValueError("GitHub webhook installation must be an object")
    installation_id = installation.get("id")
    if installation_id is not None and (isinstance(installation_id, bool) or not isinstance(installation_id, (str, int))):
        raise ValueError("Invalid GitHub webhook installation ID")
    return str(installation_id) if installation_id is not None else None


def _extract_repo_full_name(payload: dict) -> str | None:
    repository = payload.get("repository") or {}
    if not isinstance(repository, dict):
        raise ValueError("GitHub webhook repository must be an object")
    full_name = repository.get("full_name")
    return str(full_name) if full_name else None


def _resolve_owner_scope_for_installation(*, session, installation_id: str) -> str | None:
    record = GitHubAppInstallationRepository(session).get_by_installation_id(installation_id)
    return record.owner_scope if record is not None else None


def _read_protected_token(repository: GitHubTokenAccessSourceRepository, record) -> str:
    try:
        return repository.read_token(record)
    except CredentialProtectionError as exc:
        raise RepositoryAccessError(str(exc), failure_category="credential_storage_unavailable") from exc


def _token_for_workspace(*, session, workspace, settings) -> str | None:
    if workspace.access_source_type == "github_token":
        if not workspace.access_source_ref:
            raise RepositoryAccessError(
                f"Private repository access source is not configured for {workspace.repo_identity or workspace.repo_url or workspace.slug}.",
                failure_category="credential_required",
            )
        repository = GitHubTokenAccessSourceRepository(session)
        record = repository.get_by_owner_scope_and_source_ref(
            owner_scope=workspace.owner_scope,
            source_ref=workspace.access_source_ref,
        )
        if record is None:
            raise RepositoryAccessError(
                f"Private repository access source is not configured for {workspace.repo_identity or workspace.repo_url or workspace.slug}.",
                failure_category="credential_required",
            )
        return _read_protected_token(repository, record)
    return getattr(settings, "github_token", None)


def _preflight_repository_access(
    *,
    session,
    repo_ref: str,
    owner_scope: str,
    access_source_type: str,
    access_source_ref: str | None,
) -> None:
    settings = get_settings()
    if access_source_type == "github_token":
        _validate_private_access_source(
            session=session,
            repo_ref=repo_ref,
            owner_scope=owner_scope,
            access_source_ref=access_source_ref,
            max_pages=settings.github_import_max_pages,
        )
        return

    token = getattr(settings, "github_token", None) if access_source_type == "github_app_installation" else None
    try:
        metadata = GitHubClient(token=token, max_pages=settings.github_import_max_pages).get_repository_metadata(repo_ref)
    except httpx.HTTPStatusError as exc:
        if access_source_type == "github_app_installation":
            raise RepositoryAccessError(
                f"Installation-backed repository authorization failed for {repo_ref}.",
                failure_category="authorization_failed",
            ) from exc
        raise RepositoryAccessError(
            f"Repository {repo_ref} is not publicly reachable. Configure private repository access if this repository is private.",
            failure_category="credential_required",
        ) from exc
    except GitHubNetworkError as exc:
        raise RepositoryAccessError(
            f"GitHub provider or network failure while checking repository access for {repo_ref}.",
            failure_category="network_failure",
        ) from exc

    if access_source_type == "public" and metadata.get("private"):
        raise RepositoryAccessError(
            f"Repository {repo_ref} is private. Configure an owner-authorized access source before importing it.",
            failure_category="credential_required",
        )


def _validate_private_access_source(
    *,
    session,
    repo_ref: str,
    owner_scope: str,
    access_source_ref: str | None,
    max_pages: int,
) -> None:
    if not access_source_ref:
        raise RepositoryAccessError(
            f"Private repository access source is not configured for {repo_ref}.",
            failure_category="credential_required",
        )
    repository = GitHubTokenAccessSourceRepository(session)
    record = repository.get_by_owner_scope_and_source_ref(owner_scope=owner_scope, source_ref=access_source_ref)
    if record is None:
        raise RepositoryAccessError(
            f"Private repository access source is not configured for {repo_ref}.",
            failure_category="credential_required",
        )
    if canonical_github_repository(record.repo_identity) != canonical_github_repository(repo_ref):
        raise RepositoryAccessError(
            f"Private repository source {record.source_ref} is not authorized for {repo_ref}.",
            failure_category="authorization_failed",
        )
    validated_at = datetime.now(timezone.utc)
    try:
        GitHubClient(token=_read_protected_token(repository, record), max_pages=max_pages).get_repository_metadata(repo_ref)
        repository.mark_authorized(record, validated_at=validated_at)
    except (httpx.HTTPStatusError, GitHubNetworkError) as exc:
        category, status, detail = _classify_private_access_validation_failure(exc, repo_ref=repo_ref)
        repository.mark_status(record, status=status, validated_at=validated_at, error_message=detail)
        raise RepositoryAccessError(detail, failure_category=category) from exc


def _classify_private_access_validation_failure(exc: Exception, *, repo_ref: str) -> tuple[str, str, str]:
    if isinstance(exc, GitHubNetworkError):
        return "network_failure", "provider_failure", f"{PRIVATE_ACCESS_NETWORK_DETAIL} Retry validation for {repo_ref}."
    if isinstance(exc, httpx.HTTPStatusError):
        status_code = exc.response.status_code
        if status_code in {401, 403}:
            return "authorization_failed", "unauthorized", PRIVATE_ACCESS_AUTH_DETAIL
        if status_code == 404:
            return "repository_not_found", "repository_not_found", f"Repository {repo_ref} was not found for the selected private access source."
        if 400 <= status_code < 500:
            return "validation_failed", "invalid", f"GitHub rejected private repository access validation for {repo_ref}."
    return "provider_failure", "provider_failure", f"{PRIVATE_ACCESS_NETWORK_DETAIL} Retry validation for {repo_ref}."


def _validate_webhook_signature(*, body: bytes, signature: str | None, secret: str | None) -> None:
    if not secret:
        settings = get_settings()
        if settings.app_env.lower() in {"development", "test"} and settings.allow_unsigned_webhooks_local:
            return
        raise ValueError("GitHub webhook secret is required")
    if not signature or not signature.startswith("sha256="):
        raise ValueError("Missing GitHub webhook signature")
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    expected = f"sha256={digest}"
    if not hmac.compare_digest(expected, signature):
        raise ValueError("Invalid GitHub webhook signature")


def _wait_for_import_safe_checkpoint(*, session, job_id: str) -> None:
    """Poll pause status only at a boundary with no pending source writes.

    Roll back each read-only transaction before sleeping. This intentionally
    must NOT be called from an Artifact/candidate write progress callback.
    """
    while True:
        session.rollback()
        current = ImportJobRepository(session).get_by_job_id(job_id)
        state = current.status if current is not None else None
        session.rollback()
        if state == "running":
            return
        if state == "paused":
            time.sleep(0.2)
            continue
        raise ValueError(f"Import job not running at safe checkpoint: {state}")


def _build_extraction_progress_reporter(*, job_id: str, session=None):
    last_reported_processed = -1
    last_reported_at = 0.0

    def report(stats: ExtractionRunStats) -> None:
        nonlocal last_reported_processed, last_reported_at
        now = monotonic()
        should_report = (
            stats.processed_artifacts == 0
            or stats.processed_artifacts >= stats.total_artifacts
            or stats.processed_artifacts - last_reported_processed >= 5
            or now - last_reported_at >= 3.0
        )
        if not should_report:
            return

        # Use the extraction session to commit both candidates and progress atomically.
        # A second SQLite writer would deadlock with the pipeline's uncommitted
        # candidate INSERTs (observed with real pallets/click input).
        progress_session = session if session is not None else get_db_session()
        try:
            jobs_repo = ImportJobRepository(progress_session)
            
            # Do not sleep on "paused" here: candidate writes may already
            # hold SQLite's writer lock, making the admin resume impossible.
            # Pending pauses can be checked only at safe transaction boundaries.
            jobs_repo.merge_summary(
                job_id,
                summary_json={
                    "extraction_summary": stats.to_summary(),
                },
            )
            progress_session.commit()
            last_reported_processed = stats.processed_artifacts
            last_reported_at = now
        finally:
            if session is None:
                progress_session.close()

    return report
