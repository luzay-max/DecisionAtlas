"""Short admission transactions; not worker leases or SQLite execution locks."""
from __future__ import annotations

import hashlib

from sqlalchemy import or_, select, text
from sqlalchemy.orm import Session

from app.db.models import ImportHistoryQuarantine, Workspace
from app.repository_identity import canonical_github_repository


class ImportHistoryQuarantined(ValueError):
    reason_code = "import_history_quarantined"

    def __init__(self) -> None:
        super().__init__("Import history is quarantined pending recorded operator clearance.")


class ImportAdmissionChanged(ValueError):
    reason_code = "import_admission_changed"


def begin_admission(session: Session) -> None:
    """Must precede reads/writes in a fresh, clean admission Session."""
    if session.in_transaction() or session.new or session.dirty or session.deleted:
        raise RuntimeError("Import admission requires a clean transaction boundary")
    dialect = session.get_bind().dialect.name
    if dialect == "sqlite":
        session.execute(text("BEGIN IMMEDIATE"))
    elif dialect == "postgresql":
        # A waiter must see the preceding owner's committed admission, even
        # when the deployment's connection default uses a repeatable snapshot.
        session.connection(execution_options={"isolation_level": "READ COMMITTED"})
        # Match the existing SQLite busy timeout, not a worker lease TTL.
        session.execute(text("SET LOCAL lock_timeout = '30s'"))
    else:
        raise RuntimeError(f"Unsupported import admission database: {dialect}")


def lock_admission_key(session: Session, key: str) -> None:
    if session.get_bind().dialect.name == "postgresql":
        lock_id = int.from_bytes(
            hashlib.sha256(f"decisionatlas:import:{key}".encode()).digest()[:8],
            "big", signed=True,
        )
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_id})


def lock_owner_admission(session: Session, owner_scope: str) -> None:
    if not owner_scope or not owner_scope.strip():
        raise ValueError("Import owner scope is required")
    lock_admission_key(session, f"owner:{owner_scope}")


def ensure_not_quarantined(session: Session, *, owner_scope: str, repo: str) -> None:
    key = canonical_github_repository(repo)
    if key is None:
        raise ValueError("Repository must use an unambiguous GitHub owner/repo identity")
    blocked = session.scalar(select(ImportHistoryQuarantine.id).where(
        ImportHistoryQuarantine.owner_scope == owner_scope,
        ImportHistoryQuarantine.status == "active",
        or_(
            ImportHistoryQuarantine.scope_kind == "owner_scope",
            ImportHistoryQuarantine.canonical_repo_key == key,
        ),
    ).limit(1))
    if blocked is not None:
        raise ImportHistoryQuarantined()


def validate_workspace_identity(workspace: Workspace, *, owner_scope: str, repo: str) -> None:
    key = canonical_github_repository(repo)
    identities = [value for value in (workspace.repo_identity, workspace.repo_url) if value]
    if workspace.owner_scope != owner_scope or any(
        canonical_github_repository(value) != key for value in identities
    ):
        raise ValueError(f"Workspace Repository URL or owner scope cannot import {repo}")
