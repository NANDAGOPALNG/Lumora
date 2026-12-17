from datetime import datetime
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field


class SlackAuthorizeRequest(BaseModel):
    workspace_id: UUID = Field(..., description="Lumora workspace to attach the Slack connection to")


class SlackAuthorizeResponse(BaseModel):
    authorization_url: str
    expires_in: int = Field(..., description="Seconds until the OAuth state expires")


class SlackStatusResponse(BaseModel):
    """Safe metadata only: never a token, ciphertext, secret or state."""

    connected: bool
    connector_id: Optional[UUID] = None
    team_id: Optional[str] = None
    team_name: Optional[str] = None
    scopes: List[str] = []
    connected_at: Optional[datetime] = None


class SlackDisconnectResponse(BaseModel):
    disconnected: bool
    # False when Slack could not be reached / rejected the call; the stored
    # credentials are deleted either way and the app can be removed in Slack.
    token_revoked: bool
