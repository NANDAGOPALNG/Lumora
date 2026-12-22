"""Slack OAuth v2 connection flow (Stage 7A).

Implements only: starting authorization, handling the callback (state
validation, server-side code exchange, identity check, encrypted credential
storage), connection status, and disconnect with token revocation. There is
no message indexing or sync here (channel discovery and selection live in
slack_channel_service.py).

Security notes
* The callback is a browser redirect from Slack and cannot carry the
  Lumora bearer token. It is authorised solely by the single-use `state`
  created for an authenticated user in `begin_authorization` and bound to
  that user and workspace; nothing about the user is taken from the
  callback request itself.
* The state is consumed (and committed) *before* any call to Slack, so a
  replay can never trigger a second exchange.
* Nothing secret is logged: only Slack error codes and exception types.
* Tokens are decrypted only in `disconnect` (to revoke them).
"""

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional
from uuid import UUID, uuid4

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config.settings import Settings
from app.connectors.slack_client import (
    SlackAPIError,
    SlackClient,
    SlackIdentity,
    SlackTokenExchange,
    build_authorize_url,
)
from app.models.connector import Connector
from app.models.slack_installation import SlackInstallation
from app.repositories.connector_repository import ConnectorRepository
from app.repositories.oauth_state_repository import OAuthStateRepository
from app.repositories.slack_channel_selection_repository import SlackChannelSelectionRepository
from app.repositories.slack_installation_repository import SlackInstallationRepository
from app.repositories.workspace_repository import WorkspaceRepository
from app.security.token_crypto import CredentialCryptoError, TokenCipher

logger = logging.getLogger(__name__)

PROVIDER = "slack"
SLACK_CONNECTOR_TYPE = "slack"
STATE_TTL = timedelta(minutes=10)


class SlackNotConfiguredError(Exception):
    pass


class SlackWorkspaceNotFoundError(Exception):
    pass


class SlackConnectionNotFoundError(Exception):
    pass


@dataclass(frozen=True)
class CallbackOutcome:
    status: Literal["connected", "denied", "error"]
    reason: Optional[str] = None
    workspace_id: Optional[UUID] = None


@dataclass(frozen=True)
class DisconnectResult:
    token_revoked: bool


def _hash_state(state: str) -> str:
    return hashlib.sha256(state.encode("utf-8")).hexdigest()


def _aad(installation_id: UUID, connector_id: UUID, workspace_id: UUID, field: str) -> str:
    # Binds a ciphertext to its own row, connector and workspace.
    return f"lumora:slack:{installation_id}:{connector_id}:{workspace_id}:{field}"


class SlackOAuthService:
    def __init__(
        self,
        session: AsyncSession,
        settings: Optional[Settings] = None,
        client: Optional[SlackClient] = None,
        content_cleanup=None,
    ):
        self.session = session
        self.settings = settings or Settings.get_instance()
        self._client = client
        self._cleanup = content_cleanup
        self.states = OAuthStateRepository(session)
        self.installations = SlackInstallationRepository(session)
        self.selections = SlackChannelSelectionRepository(session)
        self.connectors = ConnectorRepository(session)
        self.workspaces = WorkspaceRepository(session)

    # -- configuration -----------------------------------------------------

    def _require_configured(self) -> None:
        if not self.settings.slack_configured:
            raise SlackNotConfiguredError("Slack is not configured on this server")

    def _cipher(self) -> TokenCipher:
        self._require_configured()
        try:
            return TokenCipher.from_encoded(
                self.settings.slack_token_encryption_key.get_secret_value()
            )
        except CredentialCryptoError:
            raise SlackNotConfiguredError("Slack is not configured on this server") from None

    def _slack(self) -> SlackClient:
        if self._client is not None:
            return self._client
        self._require_configured()
        return SlackClient(
            client_id=self.settings.slack_client_id,
            client_secret=self.settings.slack_client_secret.get_secret_value(),
            redirect_uri=self.settings.slack_redirect_uri,
        )

    # -- credential access for other Slack services -------------------------

    def bot_token(self, installation: SlackInstallation) -> str:
        """Decrypt this installation's bot token (backend use only: it must
        never be returned, logged or put in an exception)."""
        return self._cipher().decrypt(
            installation.encrypted_bot_token,
            context=_aad(
                installation.id, installation.connector_id, installation.workspace_id, "bot_token"
            ),
        )

    def slack_client(self) -> SlackClient:
        return self._slack()

    # -- start -------------------------------------------------------------

    async def begin_authorization(self, user_id: UUID, workspace_id: UUID) -> tuple[str, int]:
        """Create a single-use state for `user_id` and return the Slack URL."""
        self._require_configured()
        if await self.workspaces.get_by_id_and_user(workspace_id, user_id) is None:
            raise SlackWorkspaceNotFoundError("Workspace not found")

        now = datetime.now(timezone.utc)
        state = secrets.token_urlsafe(32)  # 256 bits from the OS CSPRNG
        await self.states.purge_old(now=now)
        await self.states.create(
            state_hash=_hash_state(state),
            provider=PROVIDER,
            user_id=user_id,
            workspace_id=workspace_id,
            expires_at=now + STATE_TTL,
        )
        url = build_authorize_url(
            client_id=self.settings.slack_client_id,
            redirect_uri=self.settings.slack_redirect_uri,
            scopes=self.settings.slack_bot_scopes,
            state=state,
        )
        return url, int(STATE_TTL.total_seconds())

    # -- callback ----------------------------------------------------------

    async def complete_authorization(
        self, *, state: Optional[str], code: Optional[str], error: Optional[str]
    ) -> CallbackOutcome:
        """Validate state, exchange the code and store the credentials.

        Expected failures are returned as an outcome (the router turns them
        into a redirect); only unexpected errors propagate.
        """
        if not state:
            return CallbackOutcome("error", "invalid_state")

        now = datetime.now(timezone.utc)
        row = await self.states.consume(state_hash=_hash_state(state), provider=PROVIDER, now=now)
        # Commit now: the state stays consumed even if a later step fails, and no
        # DB transaction is held open during the calls to Slack below.
        await self.session.commit()
        if row is None:
            return CallbackOutcome("error", "invalid_state")
        user_id, workspace_id = row.user_id, row.workspace_id

        if error:
            reason = "denied" if error == "access_denied" else "slack_error"
            return CallbackOutcome("denied" if reason == "denied" else "error", reason, workspace_id)
        if not code:
            return CallbackOutcome("error", "missing_code", workspace_id)

        # The user may have lost the workspace since starting the flow.
        if await self.workspaces.get_by_id_and_user(workspace_id, user_id) is None:
            return CallbackOutcome("error", "workspace_not_found")
        try:
            cipher = self._cipher()
            client = self._slack()
        except SlackNotConfiguredError:
            return CallbackOutcome("error", "not_configured", workspace_id)

        try:
            exchange = await asyncio.to_thread(client.exchange_code, code)
        except SlackAPIError as exc:
            logger.warning("Slack code exchange failed: %s", exc.code)
            return CallbackOutcome("error", "exchange_failed", workspace_id)
        if exchange.token_type != "bot" or exchange.is_enterprise_install:
            await self._revoke_quietly(client, exchange.access_token)
            return CallbackOutcome("error", "unsupported_install", workspace_id)

        try:
            identity = await asyncio.to_thread(client.auth_test, exchange.access_token)
        except SlackAPIError as exc:
            logger.warning("Slack identity check failed: %s", exc.code)
            await self._revoke_quietly(client, exchange.access_token)
            return CallbackOutcome("error", "verification_failed", workspace_id)
        if identity.team_id != exchange.team_id:
            await self._revoke_quietly(client, exchange.access_token)
            return CallbackOutcome("error", "verification_failed", workspace_id)

        try:
            reason = await self._store(user_id, workspace_id, exchange, identity, cipher, now)
        except IntegrityError:
            await self.session.rollback()
            reason = "connection_conflict"
        if reason is not None:
            await self._revoke_quietly(client, exchange.access_token)
            return CallbackOutcome("error", reason, workspace_id)
        await self.session.commit()
        return CallbackOutcome("connected", None, workspace_id)

    async def _store(
        self,
        user_id: UUID,
        workspace_id: UUID,
        exchange: SlackTokenExchange,
        identity: SlackIdentity,
        cipher: TokenCipher,
        now: datetime,
    ) -> Optional[str]:
        """Create or refresh the connector + encrypted installation.

        Returns an error reason, or None on success. One Slack connection per
        workspace: reconnecting the same Slack team refreshes its credentials;
        a different team is refused rather than silently replacing a live one.
        """
        team_name = identity.team_name or exchange.team_name or identity.team_id
        expires_at = now + timedelta(seconds=exchange.expires_in) if exchange.expires_in else None

        installation = await self.installations.get_by_workspace_owner(workspace_id, user_id)
        if installation is not None:
            if installation.team_id != identity.team_id:
                return "different_workspace_connected"
            connector_id, installation_id = installation.connector_id, installation.id
        else:
            connector = await self.connectors.create(
                Connector(
                    workspace_id=workspace_id,
                    type=SLACK_CONNECTOR_TYPE,
                    connection_name=team_name,
                    active=True,
                )
            )
            connector_id, installation_id = connector.id, uuid4()

        encrypted_bot = cipher.encrypt(
            exchange.access_token,
            context=_aad(installation_id, connector_id, workspace_id, "bot_token"),
        )
        encrypted_refresh = (
            cipher.encrypt(
                exchange.refresh_token,
                context=_aad(installation_id, connector_id, workspace_id, "refresh_token"),
            )
            if exchange.refresh_token
            else None
        )

        if installation is None:
            await self.installations.add(
                SlackInstallation(
                    id=installation_id,
                    connector_id=connector_id,
                    workspace_id=workspace_id,
                    team_id=identity.team_id,
                    team_name=team_name,
                    bot_user_id=identity.bot_user_id,
                    scopes=exchange.scope,
                    encrypted_bot_token=encrypted_bot,
                    encrypted_refresh_token=encrypted_refresh,
                    token_expires_at=expires_at,
                )
            )
        else:
            installation.team_name = team_name
            installation.bot_user_id = identity.bot_user_id
            installation.scopes = exchange.scope
            installation.encrypted_bot_token = encrypted_bot
            installation.encrypted_refresh_token = encrypted_refresh
            installation.token_expires_at = expires_at
            await self.connectors.update_for_owner(
                connector_id, user_id, {"connection_name": team_name, "active": True}
            )
            await self.session.flush()
        return None

    async def _revoke_quietly(self, client: SlackClient, token: str) -> None:
        """Best-effort revoke of a token we obtained but will not keep."""
        try:
            await asyncio.to_thread(client.revoke, token)
        except SlackAPIError as exc:
            logger.warning("Could not revoke an unused Slack token: %s", exc.code)

    # -- status / disconnect ----------------------------------------------

    async def get_status(self, user_id: UUID, workspace_id: UUID) -> Optional[SlackInstallation]:
        if await self.workspaces.get_by_id_and_user(workspace_id, user_id) is None:
            raise SlackWorkspaceNotFoundError("Workspace not found")
        return await self.installations.get_by_workspace_owner(workspace_id, user_id)

    async def disconnect(self, connector_id: UUID, user_id: UUID) -> DisconnectResult:
        installation = await self.installations.get_by_connector_owner(connector_id, user_id)
        connector = await self.connectors.get_by_id_and_workspace_owner(connector_id, user_id)
        if installation is None or connector is None or connector.type != SLACK_CONNECTOR_TYPE:
            raise SlackConnectionNotFoundError("Slack connection not found")

        # Imported content goes first, and loudly: if it cannot be fully removed we
        # stop before touching credentials, because deleting the connector would
        # orphan the documents (documents.connector_id is SET NULL on delete) and
        # leave them searchable with no way to clean them up by connector.
        installation_id = installation.id
        workspace_id = installation.workspace_id
        if self._cleanup is not None:
            from app.repositories.slack_sync_run_repository import SlackSyncRunRepository
            from app.services.slack_sync_service import SlackCleanupFailedError

            await SlackSyncRunRepository(self.session).cancel_active(installation_id, "disconnected")
            await self.session.commit()
            result = await self._cleanup.delete_documents(
                connector_id=connector_id, workspace_id=workspace_id, user_id=user_id
            )
            if result.failed:
                raise SlackCleanupFailedError("imported content could not be fully removed")

        token_revoked = False
        try:
            token = self._cipher().decrypt(
                installation.encrypted_bot_token,
                context=_aad(
                    installation.id, installation.connector_id, installation.workspace_id, "bot_token"
                ),
            )
        except (CredentialCryptoError, SlackNotConfiguredError):
            logger.error("Stored Slack credential could not be decrypted; deleting it unrevoked")
        else:
            try:
                token_revoked = await asyncio.to_thread(self._slack().revoke, token)
            except (SlackAPIError, SlackNotConfiguredError) as exc:
                logger.warning(
                    "Slack token revocation failed: %s", getattr(exc, "code", type(exc).__name__)
                )

        # Always remove our copy of the credentials: the user asked to disconnect.
        # Channel selections go with them (explicitly, and by FK cascade as a backstop).
        await self.selections.delete_for_installation(installation.id)
        await self.installations.delete(installation)
        await self.connectors.delete_for_owner(connector_id, user_id)
        await self.session.commit()
        return DisconnectResult(token_revoked=token_revoked)
