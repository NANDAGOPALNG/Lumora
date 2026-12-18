from typing import Dict, List
from uuid import UUID

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.slack_channel_selection import SlackChannelSelection


class SlackChannelSelectionRepository:
    """Selected Slack channels. Callers always pass an installation that was
    already fetched through an owner-scoped query (SlackInstallationRepository),
    so every query here is bounded to one user's installation."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def list_for_installation(self, installation_id: UUID) -> List[SlackChannelSelection]:
        result = await self.session.execute(
            select(SlackChannelSelection)
            .where(SlackChannelSelection.installation_id == installation_id)
            .order_by(func.lower(SlackChannelSelection.name), SlackChannelSelection.channel_id)
        )
        return list(result.scalars().all())

    async def count_for_installation(self, installation_id: UUID) -> int:
        result = await self.session.execute(
            select(func.count())
            .select_from(SlackChannelSelection)
            .where(SlackChannelSelection.installation_id == installation_id)
        )
        return int(result.scalar_one())

    async def replace(
        self, installation_id: UUID, desired: Dict[str, dict]
    ) -> List[SlackChannelSelection]:
        """Make the stored selection equal `desired` (channel_id -> fields).

        Runs inside the caller's transaction (nothing is committed here):
        deselected rows are deleted, kept rows have their metadata refreshed,
        new rows are inserted. The caller commits, or rolls back on error.
        """
        existing = {row.channel_id: row for row in await self.list_for_installation(installation_id)}
        stale = [channel_id for channel_id in existing if channel_id not in desired]
        if stale:
            await self.session.execute(
                delete(SlackChannelSelection).where(
                    SlackChannelSelection.installation_id == installation_id,
                    SlackChannelSelection.channel_id.in_(stale),
                )
            )
            for channel_id in stale:  # bulk DELETE bypasses the ORM: drop the stale objects
                self.session.expunge(existing.pop(channel_id))
        for channel_id, fields in desired.items():
            row = existing.get(channel_id)
            if row is None:
                self.session.add(
                    SlackChannelSelection(installation_id=installation_id, channel_id=channel_id, **fields)
                )
            else:
                for key, value in fields.items():
                    setattr(row, key, value)
        await self.session.flush()
        return await self.list_for_installation(installation_id)

    async def delete_for_installation(self, installation_id: UUID) -> None:
        await self.session.execute(
            delete(SlackChannelSelection).where(
                SlackChannelSelection.installation_id == installation_id
            )
        )
