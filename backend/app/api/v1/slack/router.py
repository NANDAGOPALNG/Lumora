"""Slack connector routes (Stage 7A): OAuth start/callback, status, disconnect.

* POST   /api/v1/connectors/slack/authorize      - authenticated; returns the Slack URL
* GET    /api/v1/connectors/slack/callback       - browser redirect from Slack (see note)
* GET    /api/v1/connectors/slack/status         - authenticated; safe metadata only
* DELETE /api/v1/connectors/slack/{connector_id} - authenticated; revoke + delete credentials

The callback cannot carry the Lumora bearer token (Slack redirects the
browser to it), so it is authorised only by the single-use state bound to
the initiating user - see SlackOAuthService. It always answers with a 302
to the frontend and never puts a token, code or state in that URL.
"""

import logging
from typing import Optional
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.dependencies import get_current_user
from app.config.settings import Settings
from app.database.session import get_db
from app.models.user import User
from app.schemas.slack import (
    SlackAuthorizeRequest,
    SlackAuthorizeResponse,
    SlackDisconnectResponse,
    SlackStatusResponse,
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


def get_slack_service(
    session: AsyncSession = Depends(get_db, scope="function"),
) -> SlackOAuthService:
    return SlackOAuthService(session)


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
) -> SlackStatusResponse:
    try:
        installation = await service.get_status(current_user.id, workspace_id)
    except SlackWorkspaceNotFoundError:
        raise _workspace_not_found()
    if installation is None:
        return SlackStatusResponse(connected=False)
    return SlackStatusResponse(
        connected=True,
        connector_id=installation.connector_id,
        team_id=installation.team_id,
        team_name=installation.team_name,
        scopes=[s for s in installation.scopes.split(",") if s],
        connected_at=installation.created_at,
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
    return SlackDisconnectResponse(disconnected=True, token_revoked=result.token_revoked)
