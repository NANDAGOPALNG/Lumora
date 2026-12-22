"""Slack connector routes: OAuth start/callback, status, disconnect (Stage 7A)
and channel discovery / selection (Stage 7B).

* POST   /api/v1/connectors/slack/authorize      - authenticated; returns the Slack URL
* GET    /api/v1/connectors/slack/callback       - browser redirect from Slack (see note)
* GET    /api/v1/connectors/slack/status         - authenticated; safe metadata only
* POST   /api/v1/connectors/slack/sync            - authenticated; queue a message import (7C)
* GET    /api/v1/connectors/slack/sync/status?workspace_id= - authenticated; latest run + counts
* DELETE /api/v1/connectors/slack/{connector_id} - authenticated; revoke + delete credentials
* GET    /api/v1/connectors/slack/channels?workspace_id= - authenticated; discoverable channels
* PUT    /api/v1/connectors/slack/channels/selection     - authenticated; save the selection

The callback cannot carry the Lumora bearer token (Slack redirects the
browser to it), so it is authorised only by the single-use state bound to
the initiating user - see SlackOAuthService. It always answers with a 302
to the frontend and never puts a token, code or state in that URL.
"""

import logging
from typing import Optional
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.config.settings import Settings
from app.database.session import get_db
from app.models.user import User
from app.api.v1.document.router import get_vector_store
from app.repositories.chunk_repository import ChunkRepository
from app.repositories.document_repository import DocumentRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.services.document_service import DocumentService
from app.services.slack_sync_runner import run_sync_in_background
from app.services.slack_sync_service import (
    SlackCleanupFailedError,
    SlackContentCleanup,
    SlackNoChannelsSelectedError,
    SlackSyncAlreadyRunningError,
    SlackSyncService,
    SlackSyncTokenError,
)
from app.schemas.slack import (
    SlackSyncRequest,
    SlackSyncRunResponse,
    SlackSyncStatusResponse,
    sync_run_to_response,
    SlackAuthorizeRequest,
    SlackAuthorizeResponse,
    SlackChannelOut,
    SlackChannelsResponse,
    SlackDisconnectResponse,
    SlackSelectedChannel,
    SlackSelectionRequest,
    SlackSelectionResponse,
    SlackStatusResponse,
    SlackUnavailableChannel,
)
from app.services.slack_channel_service import (
    SlackChannelService,
    SlackChannelsInvalidError,
    SlackRateLimitedServiceError,
    SlackScopeMissingError,
    SlackSelectionConflictError,
    SlackTokenInvalidError,
    SlackUnavailableError,
    granted_scopes,
    missing_discovery_scopes,
    missing_history_scopes,
)
from app.services.slack_oauth_service import (
    CallbackOutcome,
    SlackConnectionNotFoundError,
    SlackNotConfiguredError,
    SlackOAuthService,
    SlackWorkspaceNotFoundError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/connectors/slack", tags=["slack"])


def _content_cleanup(session: AsyncSession, vector_store) -> SlackContentCleanup:
    """Cleanup goes through the regular DocumentService (rows, stored objects, vectors)."""
    return SlackContentCleanup(
        DocumentService(
            DocumentRepository(session),
            WorkspaceRepository(session),
            ChunkRepository(session),
            vector_store,
        )
    )


def get_slack_service(
    session: AsyncSession = Depends(get_db, scope="function"),
    vector_store=Depends(get_vector_store),
) -> SlackOAuthService:
    return SlackOAuthService(session, content_cleanup=_content_cleanup(session, vector_store))


def get_slack_channel_service(
    session: AsyncSession = Depends(get_db, scope="function"),
    vector_store=Depends(get_vector_store),
) -> SlackChannelService:
    return SlackChannelService(session, content_cleanup=_content_cleanup(session, vector_store))


def get_slack_sync_service(
    session: AsyncSession = Depends(get_db, scope="function"),
) -> SlackSyncService:
    return SlackSyncService(session)


def _not_configured() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={"code": "SLACK_NOT_CONFIGURED", "message": "Slack integration is not configured"},
    )


def _workspace_not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "WORKSPACE_NOT_FOUND", "message": "Workspace not found"},
    )


@router.post("/authorize", response_model=SlackAuthorizeResponse)
async def authorize_slack(
    payload: SlackAuthorizeRequest,
    current_user: User = Depends(get_current_user),
    service: SlackOAuthService = Depends(get_slack_service),
) -> SlackAuthorizeResponse:
    try:
        url, expires_in = await service.begin_authorization(current_user.id, payload.workspace_id)
    except SlackNotConfiguredError:
        raise _not_configured()
    except SlackWorkspaceNotFoundError:
        raise _workspace_not_found()
    return SlackAuthorizeResponse(authorization_url=url, expires_in=expires_in)


def _frontend_redirect(outcome: CallbackOutcome) -> RedirectResponse:
    params = {"slack": outcome.status}
    if outcome.reason:
        params["reason"] = outcome.reason
    if outcome.workspace_id:
        params["workspace_id"] = str(outcome.workspace_id)
    base = Settings.get_instance().frontend_redirect_base
    return RedirectResponse(
        f"{base}/integrations?{urlencode(params)}",
        status_code=status.HTTP_302_FOUND,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/callback", include_in_schema=False)
async def slack_callback(
    state: Optional[str] = Query(default=None, max_length=256),
    code: Optional[str] = Query(default=None, max_length=512),
    error: Optional[str] = Query(default=None, max_length=128),
    service: SlackOAuthService = Depends(get_slack_service),
) -> RedirectResponse:
    try:
        outcome = await service.complete_authorization(state=state, code=code, error=error)
    except Exception as exc:  # noqa: BLE001 - reported, then a safe redirect
        # Type only: the message/traceback of an unexpected error could echo request data.
        logger.error("Unexpected error in Slack callback: %s", type(exc).__name__)
        outcome = CallbackOutcome("error", "server_error")
    return _frontend_redirect(outcome)


@router.get("/status", response_model=SlackStatusResponse)
async def slack_status(
    workspace_id: UUID,
    current_user: User = Depends(get_current_user),
    service: SlackOAuthService = Depends(get_slack_service),
    channels: SlackChannelService = Depends(get_slack_channel_service),
) -> SlackStatusResponse:
    try:
        installation = await service.get_status(current_user.id, workspace_id)
    except SlackWorkspaceNotFoundError:
        raise _workspace_not_found()
    if installation is None:
        return SlackStatusResponse(connected=False)
    granted = granted_scopes(installation.scopes)
    return SlackStatusResponse(
        connected=True,
        connector_id=installation.connector_id,
        team_id=installation.team_id,
        team_name=installation.team_name,
        scopes=granted,
        connected_at=installation.created_at,
        missing_scopes=missing_discovery_scopes(
            installation.scopes, Settings.get_instance().slack_bot_scopes
        ),
        private_channels_available="groups:read" in granted,
        missing_history_scopes=missing_history_scopes(
            installation.scopes, Settings.get_instance().slack_bot_scopes
        ),
        selected_channel_count=await channels.selected_count(installation.id),
    )


def _channel_error(exc: Exception) -> HTTPException:
    """Fixed, non-sensitive messages: never a token, Slack payload or id list."""
    if isinstance(exc, SlackWorkspaceNotFoundError):
        return _workspace_not_found()
    if isinstance(exc, SlackConnectionNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SLACK_NOT_CONNECTED", "message": "Slack is not connected for this workspace"},
        )
    if isinstance(exc, SlackNotConfiguredError):
        return _not_configured()
    if isinstance(exc, SlackScopeMissingError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "SLACK_SCOPE_MISSING",
                "message": "Slack needs additional permissions. Reauthorize Slack to continue.",
            },
        )
    if isinstance(exc, SlackTokenInvalidError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "SLACK_TOKEN_INVALID",
                "message": "Slack access was revoked or has expired. Reconnect Slack to continue.",
            },
        )
    if isinstance(exc, SlackRateLimitedServiceError):
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        return HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={"code": "SLACK_RATE_LIMITED", "message": "Slack is rate limiting requests. Try again shortly."},
            headers=headers,
        )
    if isinstance(exc, SlackChannelsInvalidError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "SLACK_CHANNEL_NOT_ACCESSIBLE",
                "message": "Some selected channels are not available to Lumora. Reload the list and try again.",
            },
        )
    if isinstance(exc, SlackSelectionConflictError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "SLACK_SELECTION_CONFLICT", "message": "The Slack connection changed. Reload and try again."},
        )
    return HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail={"code": "SLACK_UNAVAILABLE", "message": "Couldn’t reach Slack. Please try again."},
    )


_CHANNEL_ERRORS = (
    SlackWorkspaceNotFoundError,
    SlackConnectionNotFoundError,
    SlackNotConfiguredError,
    SlackScopeMissingError,
    SlackTokenInvalidError,
    SlackRateLimitedServiceError,
    SlackChannelsInvalidError,
    SlackSelectionConflictError,
    SlackUnavailableError,
)


def _selected_out(row) -> SlackSelectedChannel:
    return SlackSelectedChannel(
        id=row.channel_id,
        name=row.name,
        is_private=row.is_private,
        topic=row.topic or "",
        purpose=row.purpose or "",
        num_members=row.num_members,
    )


@router.get("/channels", response_model=SlackChannelsResponse)
async def list_slack_channels(
    workspace_id: UUID,
    current_user: User = Depends(get_current_user),
    service: SlackChannelService = Depends(get_slack_channel_service),
) -> SlackChannelsResponse:
    try:
        listing = await service.list_channels(current_user.id, workspace_id)
    except _CHANNEL_ERRORS as exc:
        raise _channel_error(exc)
    return SlackChannelsResponse(
        channels=[
            SlackChannelOut(
                id=item.channel.id,
                name=item.channel.name,
                is_private=item.channel.is_private,
                topic=item.channel.topic,
                purpose=item.channel.purpose,
                num_members=item.channel.num_members,
                is_member=item.channel.is_member,
                selected=item.selected,
            )
            for item in listing.channels
        ],
        unavailable_selected=[
            SlackUnavailableChannel(id=row.channel_id, name=row.name, is_private=row.is_private)
            for row in listing.unavailable_selected
        ],
        private_channels_available=listing.private_channels_available,
        missing_scopes=listing.missing_scopes,
        truncated=listing.truncated,
    )


@router.put("/channels/selection", response_model=SlackSelectionResponse)
async def save_slack_channel_selection(
    payload: SlackSelectionRequest,
    current_user: User = Depends(get_current_user),
    service: SlackChannelService = Depends(get_slack_channel_service),
) -> SlackSelectionResponse:
    try:
        saved = await service.save_selection(current_user.id, payload.workspace_id, payload.channel_ids)
    except _CHANNEL_ERRORS as exc:
        raise _channel_error(exc)
    return SlackSelectionResponse(
        selected=[_selected_out(r) for r in saved.rows],
        count=len(saved.rows),
        removed_documents=saved.removed_documents,
        cleanup_pending=saved.cleanup_pending,
    )


def _sync_error(exc: Exception) -> HTTPException:
    if isinstance(exc, SlackWorkspaceNotFoundError):
        return _workspace_not_found()
    if isinstance(exc, SlackConnectionNotFoundError):
        return HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SLACK_NOT_CONNECTED", "message": "Slack is not connected for this workspace"},
        )
    if isinstance(exc, SlackSyncAlreadyRunningError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "SLACK_SYNC_ALREADY_RUNNING", "message": "An import is already running."},
        )
    if isinstance(exc, SlackNoChannelsSelectedError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "NO_CHANNELS_SELECTED", "message": "Select at least one channel to import."},
        )
    if isinstance(exc, SlackSyncTokenError):
        return HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "SLACK_TOKEN_INVALID",
                "message": "Slack access is unusable. Reconnect Slack to continue.",
            },
        )
    return _not_configured()


_SYNC_ERRORS = (
    SlackWorkspaceNotFoundError,
    SlackConnectionNotFoundError,
    SlackSyncAlreadyRunningError,
    SlackNoChannelsSelectedError,
    SlackSyncTokenError,
    SlackNotConfiguredError,
)


@router.post("/sync", response_model=SlackSyncRunResponse, status_code=status.HTTP_202_ACCEPTED)
async def start_slack_sync(
    payload: SlackSyncRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    service: SlackSyncService = Depends(get_slack_sync_service),
) -> SlackSyncRunResponse:
    """Queue an import of the selected channels. The workspace is resolved to
    the caller's own installation server-side; no token or connector id is accepted."""
    try:
        run = await service.start(current_user.id, payload.workspace_id)
    except _SYNC_ERRORS as exc:
        raise _sync_error(exc)
    background_tasks.add_task(run_sync_in_background, run.id)
    return sync_run_to_response(run)


@router.get("/sync/status", response_model=SlackSyncStatusResponse)
async def slack_sync_status(
    workspace_id: UUID,
    current_user: User = Depends(get_current_user),
    service: SlackSyncService = Depends(get_slack_sync_service),
) -> SlackSyncStatusResponse:
    try:
        result = await service.status(current_user.id, workspace_id)
    except _SYNC_ERRORS as exc:
        raise _sync_error(exc)
    return SlackSyncStatusResponse(
        run=sync_run_to_response(result.run) if result.run is not None else None,
        documents_imported=result.documents_imported,
        selected_channel_count=result.selected_channel_count,
    )


@router.delete("/{connector_id}", response_model=SlackDisconnectResponse)
async def disconnect_slack(
    connector_id: UUID,
    current_user: User = Depends(get_current_user),
    service: SlackOAuthService = Depends(get_slack_service),
) -> SlackDisconnectResponse:
    try:
        result = await service.disconnect(connector_id, current_user.id)
    except SlackConnectionNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "CONNECTOR_NOT_FOUND", "message": "Connector not found"},
        )
    except SlackCleanupFailedError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "code": "SLACK_CLEANUP_FAILED",
                "message": "Imported Slack content could not be fully removed. Nothing was disconnected; try again.",
            },
        )
    return SlackDisconnectResponse(disconnected=True, token_revoked=result.token_revoked)
