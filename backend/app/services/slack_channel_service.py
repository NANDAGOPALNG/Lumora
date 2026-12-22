"""Slack channel discovery and selection (Stage 7B).

Lists the channels the installed bot can see (conversations.list) and stores
the user's selection. It never reads messages, threads or files, and
selecting a channel imports nothing: syncing is a later stage.

Security notes
* Every entry point first resolves the Lumora workspace through
  Workspace.user_id and the installation through an owner-scoped join, so
  another user's workspace or installation is indistinguishable from a
  missing one. No installation or connector id is accepted from a client.
* The bot token is decrypted here, on the backend, only to call Slack. It is
  never returned, logged or placed in an exception; errors carry only
  sanitised Slack error codes.
* Selection metadata always comes from Slack, never from the browser, and
  every submitted channel id is checked against what the bot can currently
  discover.
* The DB connection is released before the (slow) Slack calls.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence
from uuid import UUID

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings
from app.connectors.slack_client import (
    SlackAPIError,
    SlackChannel,
    SlackClient,
    SlackRateLimitedError,
)
from app.models.slack_channel_selection import SlackChannelSelection
from app.models.slack_installation import SlackInstallation
from app.repositories.slack_channel_selection_repository import SlackChannelSelectionRepository
from app.repositories.slack_installation_repository import SlackInstallationRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.security.token_crypto import CredentialCryptoError
from app.services.slack_oauth_service import (
    SlackConnectionNotFoundError,
    SlackNotConfiguredError,
    SlackOAuthService,
    SlackWorkspaceNotFoundError,
)

logger = logging.getLogger(__name__)

PUBLIC_SCOPE = "channels:read"
PRIVATE_SCOPE = "groups:read"

# Slack error codes that mean the stored token no longer works.
_TOKEN_INVALID_CODES = frozenset(
    {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"}
)


class SlackScopeMissingError(Exception):
    """The installation lacks channels:read; the user must reauthorize."""


class SlackTokenInvalidError(Exception):
    """The token was revoked/expired (or cannot be decrypted); reconnect."""


class SlackRateLimitedServiceError(Exception):
    def __init__(self, retry_after: Optional[int]):
        super().__init__("rate limited")
        self.retry_after = retry_after


class SlackUnavailableError(Exception):
    """Slack could not be reached or answered unexpectedly."""


class SlackChannelsInvalidError(Exception):
    def __init__(self, count: int):
        super().__init__(f"{count} channel(s) not accessible")
        self.count = count


class SlackSelectionConflictError(Exception):
    """A concurrent change (save, disconnect) collided with this save."""


def granted_scopes(scope_string: str) -> List[str]:
    return [s.strip() for s in (scope_string or "").split(",") if s.strip()]


def missing_discovery_scopes(granted: str, configured: str) -> List[str]:
    """Discovery scopes this installation lacks and that reauthorizing can add.

    channels:read is always needed. groups:read is needed only if the server
    is configured to request it (an operator who removed it from
    SLACK_BOT_SCOPES has chosen public-only discovery; nagging users to
    reauthorize would never resolve it).
    """
    have = set(granted_scopes(granted))
    wanted = [PUBLIC_SCOPE] + ([PRIVATE_SCOPE] if PRIVATE_SCOPE in granted_scopes(configured) else [])
    return [scope for scope in wanted if scope not in have]


HISTORY_PUBLIC_SCOPE = "channels:history"
HISTORY_PRIVATE_SCOPE = "groups:history"


def missing_history_scopes(granted: str, configured: str) -> List[str]:
    """History scopes the server requests but this installation lacks.

    groups:read does NOT imply groups:history, so each is checked on its own.
    Only scopes the operator configured are reported (otherwise reauthorizing
    could never resolve them)."""
    have = set(granted_scopes(granted))
    wanted = [s for s in (HISTORY_PUBLIC_SCOPE, HISTORY_PRIVATE_SCOPE) if s in granted_scopes(configured)]
    return [scope for scope in wanted if scope not in have]


@dataclass(frozen=True)
class SelectionSaved:
    rows: List[SlackChannelSelection]
    removed_documents: int = 0
    cleanup_pending: bool = False


@dataclass(frozen=True)
class DiscoveredChannel:
    channel: SlackChannel
    selected: bool


@dataclass(frozen=True)
class ChannelListing:
    channels: List[DiscoveredChannel]
    unavailable_selected: List[SlackChannelSelection]
    private_channels_available: bool
    missing_scopes: List[str]
    truncated: bool


@dataclass(frozen=True)
class _Discovery:
    channels: List[SlackChannel]
    truncated: bool
    private_available: bool
    missing_scopes: List[str]


class SlackChannelService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Optional[Settings] = None,
        client: Optional[SlackClient] = None,
        content_cleanup=None,
    ):
        self.session = session
        self.settings = settings or Settings.get_instance()
        self._oauth = SlackOAuthService(session, self.settings, client)
        self._cleanup = content_cleanup
        self.installations = SlackInstallationRepository(session)
        self.selections = SlackChannelSelectionRepository(session)
        self.workspaces = WorkspaceRepository(session)

    # -- helpers -----------------------------------------------------------

    async def _installation(self, user_id: UUID, workspace_id: UUID) -> SlackInstallation:
        if await self.workspaces.get_by_id_and_user(workspace_id, user_id) is None:
            raise SlackWorkspaceNotFoundError("Workspace not found")
        installation = await self.installations.get_by_workspace_owner(workspace_id, user_id)
        if installation is None:
            raise SlackConnectionNotFoundError("Slack is not connected for this workspace")
        return installation

    async def _discover(self, installation: SlackInstallation) -> _Discovery:
        """Call conversations.list for this installation. Releases the DB
        connection first, so the caller must not touch ORM objects afterwards."""
        configured = self.settings.slack_bot_scopes
        granted = installation.scopes
        missing = missing_discovery_scopes(granted, configured)
        if PUBLIC_SCOPE in missing:
            raise SlackScopeMissingError("channels:read not granted")
        private_available = PRIVATE_SCOPE in granted_scopes(granted)

        try:
            token = self._oauth.bot_token(installation)
            client = self._oauth.slack_client()
        except (CredentialCryptoError, SlackNotConfiguredError):
            logger.error("Stored Slack credential could not be used for channel discovery")
            raise SlackTokenInvalidError("credential unusable") from None

        await self.session.rollback()  # end the read transaction before the network calls
        try:
            channels, truncated = await asyncio.to_thread(
                client.list_channels, token, include_private=private_available
            )
        except SlackRateLimitedError as exc:
            logger.warning("Slack channel discovery rate limited")
            raise SlackRateLimitedServiceError(exc.retry_after) from None
        except SlackAPIError as exc:
            logger.warning("Slack channel discovery failed: %s", exc.code)
            if exc.code == "missing_scope":
                raise SlackScopeMissingError("missing_scope") from None
            if exc.code in _TOKEN_INVALID_CODES:
                raise SlackTokenInvalidError(exc.code) from None
            raise SlackUnavailableError(exc.code) from None
        return _Discovery(channels, truncated, private_available, missing)

    # -- list --------------------------------------------------------------

    async def list_channels(self, user_id: UUID, workspace_id: UUID) -> ChannelListing:
        installation = await self._installation(user_id, workspace_id)
        installation_id = installation.id
        discovery = await self._discover(installation)

        saved = await self.selections.list_for_installation(installation_id)
        saved_ids = {row.channel_id for row in saved}
        found_ids = {c.id for c in discovery.channels}
        channels = sorted(discovery.channels, key=lambda c: (c.name.lower(), c.id))
        return ChannelListing(
            channels=[DiscoveredChannel(c, c.id in saved_ids) for c in channels],
            # Saved channels Slack no longer lists. Not reported when the listing
            # was cut short: they may simply be beyond the cap.
            unavailable_selected=[]
            if discovery.truncated
            else [row for row in saved if row.channel_id not in found_ids],
            private_channels_available=discovery.private_available,
            missing_scopes=discovery.missing_scopes,
            truncated=discovery.truncated,
        )

    # -- save --------------------------------------------------------------

    async def get_selection(self, user_id: UUID, workspace_id: UUID) -> List[SlackChannelSelection]:
        installation = await self._installation(user_id, workspace_id)
        return await self.selections.list_for_installation(installation.id)

    async def selected_count(self, installation_id: UUID) -> int:
        return await self.selections.count_for_installation(installation_id)

    async def save_selection(
        self, user_id: UUID, workspace_id: UUID, channel_ids: Sequence[str]
    ) -> SelectionSaved:
        """Make the stored selection exactly `channel_ids` (deduplicated).

        Every id must be a channel the bot can discover right now, and the
        stored name/privacy/topic come from Slack. An empty list clears the
        selection without contacting Slack, so it works even if the token has
        since been revoked.
        """
        wanted = list(dict.fromkeys(channel_ids))
        installation = await self._installation(user_id, workspace_id)
        installation_id = installation.id

        desired: Dict[str, dict] = {}
        if wanted:
            discovery = await self._discover(installation)
            by_id = {c.id: c for c in discovery.channels}
            unknown = [cid for cid in wanted if cid not in by_id]
            if unknown:
                raise SlackChannelsInvalidError(len(unknown))
            for cid in wanted:
                ch = by_id[cid]
                desired[cid] = {
                    "name": ch.name,
                    "is_private": ch.is_private,
                    "topic": ch.topic or None,
                    "purpose": ch.purpose or None,
                    "num_members": ch.num_members,
                    "is_archived": False,
                }

        # Re-check ownership and existence now: the connection may have been
        # removed while Slack was being called.
        installation = await self._installation(user_id, workspace_id)
        if installation.id != installation_id:
            raise SlackSelectionConflictError("installation changed")
        try:
            previous = {r.channel_id for r in await self.selections.list_for_installation(installation_id)}
            rows = await self.selections.replace(installation_id, desired)
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            raise SlackSelectionConflictError("concurrent change") from None
        except Exception:
            await self.session.rollback()
            raise

        removed_channels = previous - set(desired)
        removed = 0
        pending = False
        if removed_channels and self._cleanup is not None:
            # The selection is already saved; a cleanup failure is reported (and
            # retried by the next import's self-healing step), never hidden.
            try:
                result = await self._cleanup.delete_documents(
                    connector_id=installation.connector_id,
                    workspace_id=workspace_id,
                    user_id=user_id,
                    channel_ids=removed_channels,
                )
                removed, pending = result.deleted, result.failed > 0
            except Exception as exc:  # noqa: BLE001 - reported to the caller as cleanup_pending
                logger.error("Slack deselection cleanup failed: %s", type(exc).__name__)
                await self.session.rollback()
                pending = True
        return SelectionSaved(rows=rows, removed_documents=removed, cleanup_pending=pending)
