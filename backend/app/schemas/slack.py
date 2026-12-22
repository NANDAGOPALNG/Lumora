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
    # History scopes (channels:history / groups:history) the server requests but
    # this installation lacks; non-empty means "reauthorize Slack" before importing.
    missing_history_scopes: List[str] = []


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
    # Imported documents removed because their channel was deselected, and
    # whether some could not be removed yet (they are retried on the next import).
    removed_documents: int = 0
    cleanup_pending: bool = False


# ---------------------------------------------------------------- message import (7C)

# Fixed, user-safe wording for per-channel / run outcome codes. The raw Slack
# error is never shown. `reauthorize` tells the UI to offer the OAuth flow again.
CHANNEL_CODE_MESSAGES = {
    "not_in_channel": "Lumora isn’t in this channel. Invite Lumora to it in Slack, then import again.",
    "missing_scope": "Slack hasn’t granted permission to read this channel’s messages. Reauthorize Slack.",
    "channel_unavailable": "This channel is archived or no longer available to Lumora.",
    "rate_limited": "Slack is limiting requests. Try again later.",
    "time_limit": "The import reached its time limit before this channel finished. Run it again to continue.",
    "slack_error": "Slack returned an error for this channel. Try again later.",
}
RUN_CODE_MESSAGES = {
    "token_invalid": "Slack access was revoked or has expired. Reconnect Slack to continue.",
    "interrupted": "The import was interrupted (the server restarted or stopped). Start it again; nothing is duplicated.",
    "connection_not_found": "The Slack connection no longer exists.",
    "no_channels_selected": "No channels are selected.",
    "all_channels_failed": "None of the selected channels could be imported.",
    "time_limit": "The import reached its time limit. Run it again to continue.",
    "internal_error": "The import failed unexpectedly. Try again.",
    "disconnected": "Slack was disconnected during the import.",
}
_REAUTH_CODES = {"missing_scope", "token_invalid"}


class SlackSyncChannelResult(BaseModel):
    channel_id: str
    name: str
    status: str  # ok | partial | failed
    code: Optional[str] = None
    message: Optional[str] = None
    reauthorize: bool = False
    threads_added: int = 0
    threads_updated: int = 0
    threads_unchanged: int = 0
    threads_skipped: int = 0
    threads_failed: int = 0
    truncated: bool = False


class SlackSyncRunResponse(BaseModel):
    id: UUID
    status: str  # queued | running | completed | completed_with_errors | failed
    active: bool
    error_code: Optional[str] = None
    message: Optional[str] = None
    reauthorize: bool = False
    created_at: datetime
    started_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    channels_total: int = 0
    channels_completed: int = 0
    channels_failed: int = 0
    threads_added: int = 0
    threads_updated: int = 0
    threads_unchanged: int = 0
    threads_skipped: int = 0
    threads_failed: int = 0
    messages_seen: int = 0
    documents_deleted: int = 0
    channel_results: List[SlackSyncChannelResult] = []


class SlackSyncStatusResponse(BaseModel):
    run: Optional[SlackSyncRunResponse] = None
    documents_imported: int = 0
    selected_channel_count: int = 0


class SlackSyncRequest(BaseModel):
    workspace_id: UUID


def sync_run_to_response(run) -> SlackSyncRunResponse:
    results = []
    for item in run.channel_results or []:
        code = item.get("code")
        results.append(
            SlackSyncChannelResult(
                channel_id=str(item.get("channel_id", "")),
                name=str(item.get("name", "")),
                status=str(item.get("status", "failed")),
                code=code,
                message=CHANNEL_CODE_MESSAGES.get(code, CHANNEL_CODE_MESSAGES["slack_error"]) if code else None,
                reauthorize=code in _REAUTH_CODES,
                threads_added=int(item.get("threads_added", 0)),
                threads_updated=int(item.get("threads_updated", 0)),
                threads_unchanged=int(item.get("threads_unchanged", 0)),
                threads_skipped=int(item.get("threads_skipped", 0)),
                threads_failed=int(item.get("threads_failed", 0)),
                truncated=bool(item.get("truncated", False)),
            )
        )
    code = run.error_code
    return SlackSyncRunResponse(
        id=run.id,
        status=run.status,
        active=run.status in ("queued", "running"),
        error_code=code,
        message=RUN_CODE_MESSAGES.get(code, RUN_CODE_MESSAGES["internal_error"]) if code else None,
        reauthorize=code in _REAUTH_CODES or any(r.reauthorize for r in results),
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        channels_total=run.channels_total,
        channels_completed=run.channels_completed,
        channels_failed=run.channels_failed,
        threads_added=run.threads_added,
        threads_updated=run.threads_updated,
        threads_unchanged=run.threads_unchanged,
        threads_skipped=run.threads_skipped,
        threads_failed=run.threads_failed,
        messages_seen=run.messages_seen,
        documents_deleted=run.documents_deleted,
        channel_results=results,
    )
