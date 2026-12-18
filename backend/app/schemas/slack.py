from datetime import datetime
from typing import List, Optional
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints
from typing_extensions import Annotated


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
    # Scopes channel discovery needs that this installation was not granted
    # (empty = nothing to do). A non-empty list means "reauthorize Slack".
    missing_scopes: List[str] = []
    private_channels_available: bool = False
    # Read from our database, so it needs no call to Slack.
    selected_channel_count: int = 0


class SlackDisconnectResponse(BaseModel):
    disconnected: bool
    # False when Slack could not be reached / rejected the call; the stored
    # credentials are deleted either way and the app can be removed in Slack.
    token_revoked: bool


# Slack channel IDs are upper-case alphanumeric (C... public, G... private).
SlackChannelId = Annotated[str, StringConstraints(pattern=r"^[A-Z0-9]{3,32}$")]


class SlackChannelOut(BaseModel):
    id: str
    name: str
    is_private: bool
    topic: str = ""
    purpose: str = ""
    num_members: Optional[int] = None
    is_member: bool = False
    selected: bool = False


class SlackUnavailableChannel(BaseModel):
    """A saved selection Slack no longer lists (archived, deleted, or the bot lost access)."""

    id: str
    name: str
    is_private: bool


class SlackChannelsResponse(BaseModel):
    channels: List[SlackChannelOut]
    unavailable_selected: List[SlackUnavailableChannel] = []
    private_channels_available: bool
    missing_scopes: List[str] = []
    # True when the page cap was hit: the list is incomplete.
    truncated: bool = False


class SlackSelectionRequest(BaseModel):
    workspace_id: UUID
    channel_ids: List[SlackChannelId] = Field(
        default_factory=list, max_length=1000, description="Complete desired selection; [] clears it"
    )


class SlackSelectedChannel(BaseModel):
    id: str
    name: str
    is_private: bool
    topic: str = ""
    purpose: str = ""
    num_members: Optional[int] = None


class SlackSelectionResponse(BaseModel):
    selected: List[SlackSelectedChannel]
    count: int
