import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import DateTime, ForeignKey, Index, Integer, JSON, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base

# Run lifecycle. queued/running are "active": at most one per installation.
STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_COMPLETED_WITH_ERRORS = "completed_with_errors"
STATUS_FAILED = "failed"
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)


class SlackSyncRun(Base):
    """One import of a Slack installation's selected channels (Stage 7C).

    Doubles as the job record for the in-process background task: the
    `heartbeat_at` column lets a later request tell a live run from one whose
    process died (see SlackSyncService.expire_stale_runs). Holds only counters,
    fixed error codes and per-channel result codes: never message text,
    tokens or raw Slack responses.

    Ownership: `installation_id` -> slack_installations (one per Lumora
    workspace). `user_id` / `workspace_id` are kept so the background task
    can re-verify ownership with the same owner-scoped queries the API uses.
    """

    __tablename__ = "slack_sync_runs"
    __table_args__ = (
        # At most one active run per installation, enforced by the database.
        Index(
            "uq_slack_sync_runs_one_active",
            "installation_id",
            unique=True,
            postgresql_where=text("status IN ('queued', 'running')"),
            sqlite_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    installation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("slack_installations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default=STATUS_QUEUED)
    error_code: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Set in Python as well (microsecond precision) so "latest run" ordering is
    # unambiguous even where the database clock has one-second resolution.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        default=lambda: datetime.now(timezone.utc),
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    channels_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    channels_completed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    channels_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    threads_added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    threads_updated: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    threads_unchanged: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    threads_skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    threads_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    messages_seen: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    documents_deleted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # [{channel_id, name, status, code, threads_added, ...}] - codes only.
    channel_results: Mapped[Optional[List[Dict[str, Any]]]] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"), nullable=True
    )
