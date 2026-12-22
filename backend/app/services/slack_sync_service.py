"""Slack message import: starting a run, reporting status, and cleanup (Stage 7C).

The import itself runs in slack_sync_runner.py. Everything here is what an API
request does: verify ownership, refuse bad states, create the run record.

Imported threads are ordinary Documents owned by the Slack connector
(`connector_id`), with source_id "<channel_id>:<thread_ts>", so the existing
DocumentService / ingestion pipeline / Qdrant index / retrieval serve them
unchanged.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable, List, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings
from app.connectors.slack_client import SlackClient
from app.models.slack_sync_run import STATUS_QUEUED, SlackSyncRun
from app.repositories.slack_channel_selection_repository import SlackChannelSelectionRepository
from app.repositories.slack_installation_repository import SlackInstallationRepository
from app.repositories.slack_sync_run_repository import SlackSyncRunRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.security.token_crypto import CredentialCryptoError
from app.services.document_service import DocumentService
from app.services.slack_oauth_service import (
    SlackConnectionNotFoundError,
    SlackNotConfiguredError,
    SlackOAuthService,
    SlackWorkspaceNotFoundError,
)
from app.vector_store import QdrantIntegrationError

logger = logging.getLogger(__name__)

SLACK_SOURCE_SEP = ":"


class SlackSyncAlreadyRunningError(Exception):
    def __init__(self, run: Optional[SlackSyncRun]):
        super().__init__("A Slack import is already running")
        self.run = run


class SlackNoChannelsSelectedError(Exception):
    pass


class SlackSyncTokenError(Exception):
    """The stored credential cannot be used (revoked/undecryptable): reconnect."""


class SlackCleanupFailedError(Exception):
    """Imported content could not be fully removed; nothing was disconnected."""


def make_source_id(channel_id: str, thread_ts: str) -> str:
    return f"{channel_id}{SLACK_SOURCE_SEP}{thread_ts}"


def channel_of_source_id(source_id: Optional[str]) -> Optional[str]:
    """The channel id part of a Slack source_id, or None if it isn't one
    (so cleanup can never act on a document whose identity it doesn't recognise)."""
    if not source_id or SLACK_SOURCE_SEP not in source_id:
        return None
    channel, _, rest = source_id.partition(SLACK_SOURCE_SEP)
    return channel if channel and rest else None


@dataclass(frozen=True)
class CleanupResult:
    deleted: int = 0
    failed: int = 0


class SlackContentCleanup:
    """Removes imported Slack documents: PostgreSQL rows (chunks cascade), the
    stored objects and the Qdrant vectors, through DocumentService.

    Strictly scoped: only documents whose `connector_id` is the given Slack
    connector AND whose workspace matches AND whose source_id parses as a Slack
    identity for one of the given channels are ever touched. Other connectors'
    documents, manual uploads and other workspaces are unreachable from here.
    """

    def __init__(self, document_service: DocumentService):
        self.documents = document_service

    async def delete_documents(
        self,
        *,
        connector_id: UUID,
        workspace_id: UUID,
        user_id: UUID,
        channel_ids: Optional[Iterable[str]] = None,
        keep_channel_ids: Optional[Iterable[str]] = None,
    ) -> CleanupResult:
        """Delete this connector's Slack documents.

        channel_ids=None means every Slack channel; otherwise only those.
        keep_channel_ids, if given, spares those channels (used to remove
        everything *except* the currently selected ones)."""
        only = set(channel_ids) if channel_ids is not None else None
        keep = set(keep_channel_ids) if keep_channel_ids is not None else set()
        candidates = await self.documents.document_repository.get_by_connector(connector_id)

        deleted = failed = 0
        for doc in candidates:
            if doc.connector_id != connector_id or doc.workspace_id != workspace_id:
                continue  # defence in depth: never touch anything else
            channel = channel_of_source_id(doc.source_id)
            if channel is None or channel in keep:
                continue
            if only is not None and channel not in only:
                continue
            try:
                # Vectors first and loudly: if Qdrant is unreachable the row
                # stays, so a retry can still find and remove everything.
                await self.documents.vector_store.delete_document_chunks(doc.id)
            except QdrantIntegrationError:
                logger.warning("Slack cleanup could not remove vectors for one document")
                failed += 1
                continue
            await self.documents.delete_document_for_user(doc.id, user_id)
            deleted += 1
        return CleanupResult(deleted=deleted, failed=failed)


@dataclass(frozen=True)
class SyncStatus:
    run: Optional[SlackSyncRun]
    documents_imported: int
    selected_channel_count: int


class SlackSyncService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Optional[Settings] = None,
        client: Optional[SlackClient] = None,
    ):
        self.session = session
        self.settings = settings or Settings.get_instance()
        self._oauth = SlackOAuthService(session, self.settings, client)
        self.installations = SlackInstallationRepository(session)
        self.selections = SlackChannelSelectionRepository(session)
        self.runs = SlackSyncRunRepository(session)
        self.workspaces = WorkspaceRepository(session)

    async def _installation(self, user_id: UUID, workspace_id: UUID):
        if await self.workspaces.get_by_id_and_user(workspace_id, user_id) is None:
            raise SlackWorkspaceNotFoundError("Workspace not found")
        installation = await self.installations.get_by_workspace_owner(workspace_id, user_id)
        if installation is None:
            raise SlackConnectionNotFoundError("Slack is not connected for this workspace")
        return installation

    async def start(self, user_id: UUID, workspace_id: UUID) -> SlackSyncRun:
        """Record a new queued run. The caller then schedules the background
        task with the returned run's id. Ids and tokens never come from the client."""
        installation = await self._installation(user_id, workspace_id)
        installation_id = installation.id

        # A run whose process died must not block new imports forever.
        await self.runs.expire_stale(installation_id, self.settings.slack_sync_stale_after_seconds)
        await self.session.commit()

        selected = await self.selections.count_for_installation(installation_id)
        if selected == 0:
            raise SlackNoChannelsSelectedError("No channels are selected")
        try:
            self._oauth.bot_token(installation)  # fail early if the credential is unusable
        except (CredentialCryptoError, SlackNotConfiguredError):
            raise SlackSyncTokenError("credential unusable") from None

        now = datetime.now(timezone.utc)
        run = SlackSyncRun(
            installation_id=installation_id,
            workspace_id=workspace_id,
            user_id=user_id,
            status=STATUS_QUEUED,
            heartbeat_at=now,
            channels_total=selected,
        )
        if not await self.runs.create_if_none_active(run):
            await self.session.rollback()
            active = await self.runs.latest_for_installation(installation_id)
            raise SlackSyncAlreadyRunningError(active)
        await self.session.commit()
        return run

    async def status(self, user_id: UUID, workspace_id: UUID) -> SyncStatus:
        installation = await self._installation(user_id, workspace_id)
        installation_id, connector_id = installation.id, installation.connector_id
        if await self.runs.expire_stale(installation_id, self.settings.slack_sync_stale_after_seconds):
            await self.session.commit()
        run = await self.runs.latest_for_installation(installation_id)
        return SyncStatus(
            run=run,
            documents_imported=await self.runs.count_documents(connector_id),
            selected_channel_count=await self.selections.count_for_installation(installation_id),
        )
