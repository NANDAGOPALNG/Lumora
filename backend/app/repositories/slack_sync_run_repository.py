from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.slack_sync_run import (
    ACTIVE_STATUSES,
    STATUS_FAILED,
    STATUS_RUNNING,
    SlackSyncRun,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class SlackSyncRunRepository:
    """Sync-run bookkeeping. Callers pass ids they already resolved through
    owner-scoped installation queries; nothing here accepts client input."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_if_none_active(self, run: SlackSyncRun) -> bool:
        """Insert `run`; False if the installation already has an active one
        (the partial unique index decides, so two concurrent requests cannot
        both start)."""
        try:
            async with self.session.begin_nested():
                self.session.add(run)
                await self.session.flush()
        except IntegrityError:
            return False
        return True

    async def get(self, run_id: UUID) -> Optional[SlackSyncRun]:
        result = await self.session.execute(select(SlackSyncRun).where(SlackSyncRun.id == run_id))
        return result.scalar_one_or_none()

    async def latest_for_installation(self, installation_id: UUID) -> Optional[SlackSyncRun]:
        result = await self.session.execute(
            select(SlackSyncRun)
            .where(SlackSyncRun.installation_id == installation_id)
            .order_by(SlackSyncRun.created_at.desc(), SlackSyncRun.id)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def expire_stale(self, installation_id: UUID, stale_after_seconds: int) -> int:
        """Mark active runs with no recent heartbeat as interrupted."""
        cutoff = _now() - timedelta(seconds=stale_after_seconds)
        result = await self.session.execute(
            update(SlackSyncRun)
            .where(
                SlackSyncRun.installation_id == installation_id,
                SlackSyncRun.status.in_(ACTIVE_STATUSES),
                SlackSyncRun.heartbeat_at < cutoff,
            )
            .values(status=STATUS_FAILED, error_code="interrupted", finished_at=_now())
        )
        return result.rowcount or 0

    async def cancel_active(self, installation_id: UUID, error_code: str) -> int:
        """Stop an active run (its task notices at its next heartbeat)."""
        result = await self.session.execute(
            update(SlackSyncRun)
            .where(
                SlackSyncRun.installation_id == installation_id,
                SlackSyncRun.status.in_(ACTIVE_STATUSES),
            )
            .values(status=STATUS_FAILED, error_code=error_code, finished_at=_now())
        )
        return result.rowcount or 0

    async def touch(self, run_id: UUID) -> bool:
        """Heartbeat. False means the run is no longer `running` (it was
        cancelled or expired), so its task must stop."""
        result = await self.session.execute(
            update(SlackSyncRun)
            .where(SlackSyncRun.id == run_id, SlackSyncRun.status == STATUS_RUNNING)
            .values(heartbeat_at=_now())
        )
        return bool(result.rowcount)

    async def count_documents(self, connector_id: UUID) -> int:
        result = await self.session.execute(
            select(func.count()).select_from(Document).where(Document.connector_id == connector_id)
        )
        return int(result.scalar_one())
