from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.slack_installation import SlackInstallation
from app.models.workspace import Workspace


class SlackInstallationRepository:
    """Slack installations. Reads exposed to users are scoped through
    Workspace.user_id in the query itself (join), like ConnectorRepository."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def get_by_workspace_owner(
        self, workspace_id: UUID, user_id: UUID
    ) -> Optional[SlackInstallation]:
        result = await self.session.execute(
            select(SlackInstallation)
            .join(Workspace, Workspace.id == SlackInstallation.workspace_id)
            .where(SlackInstallation.workspace_id == workspace_id, Workspace.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def get_by_connector_owner(
        self, connector_id: UUID, user_id: UUID
    ) -> Optional[SlackInstallation]:
        result = await self.session.execute(
            select(SlackInstallation)
            .join(Workspace, Workspace.id == SlackInstallation.workspace_id)
            .where(SlackInstallation.connector_id == connector_id, Workspace.user_id == user_id)
        )
        return result.scalar_one_or_none()

    async def add(self, installation: SlackInstallation) -> SlackInstallation:
        self.session.add(installation)
        await self.session.flush()
        return installation

    async def delete(self, installation: SlackInstallation) -> None:
        await self.session.delete(installation)
        await self.session.flush()
