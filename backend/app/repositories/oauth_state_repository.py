from datetime import datetime, timedelta, timezone
from typing import Optional
from uuid import UUID

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.oauth_state import OAuthState


class OAuthStateRepository:
    """Persistence for single-use OAuth state (digests only)."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def create(
        self,
        *,
        state_hash: str,
        provider: str,
        user_id: UUID,
        workspace_id: UUID,
        expires_at: datetime,
    ) -> OAuthState:
        row = OAuthState(
            state_hash=state_hash,
            provider=provider,
            user_id=user_id,
            workspace_id=workspace_id,
            expires_at=expires_at,
        )
        self.session.add(row)
        await self.session.flush()
        return row

    async def consume(
        self, *, state_hash: str, provider: str, now: datetime
    ) -> Optional[OAuthState]:
        """Atomically mark a valid state consumed and return it.

        One UPDATE ... WHERE consumed_at IS NULL AND expires_at > now: of any
        number of concurrent/repeated callbacks presenting the same state,
        exactly one sees rowcount == 1. Unknown, expired, already-consumed
        or wrong-provider states all return None (indistinguishable to
        callers, by design).
        """
        result = await self.session.execute(
            update(OAuthState)
            .where(
                OAuthState.state_hash == state_hash,
                OAuthState.provider == provider,
                OAuthState.consumed_at.is_(None),
                OAuthState.expires_at > now,
            )
            .values(consumed_at=now)
        )
        if result.rowcount != 1:
            return None
        row = await self.session.execute(
            select(OAuthState).where(OAuthState.state_hash == state_hash)
        )
        return row.scalar_one()

    async def purge_old(self, *, now: datetime, keep_for: timedelta = timedelta(days=1)) -> None:
        """Opportunistic cleanup of long-expired rows."""
        await self.session.execute(
            delete(OAuthState).where(OAuthState.expires_at < now - keep_for)
        )
