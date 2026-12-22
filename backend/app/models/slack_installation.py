import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class SlackInstallation(Base):
    """The Slack app installation (and its encrypted credentials) behind a
    `type="slack"` Connector.

    Credentials live here, not on `connectors`, so that table keeps its
    "never holds a credential" guarantee. Tokens are stored only as
    AES-256-GCM ciphertext (app.security.token_crypto) bound to this row's
    id, connector and workspace; no column ever holds a plaintext token.

    * `connector_id` is UNIQUE and cascades: deleting the connector deletes
      its credentials.
    * `workspace_id` is UNIQUE: one Slack connection per Lumora workspace,
      enforced by the database rather than only by service code.
    * `encrypted_refresh_token` / `token_expires_at` exist so Slack token
      rotation can be supported later. They are only *stored* today; refresh
      is NOT implemented.
    """

    __tablename__ = "slack_installations"

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    connector_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("connectors.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    team_id: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    team_name: Mapped[str] = mapped_column(String, nullable=False)
    bot_user_id: Mapped[str] = mapped_column(String(32), nullable=False)
    scopes: Mapped[str] = mapped_column(Text, nullable=False, default="")
    encrypted_bot_token: Mapped[str] = mapped_column(Text, nullable=False)
    encrypted_refresh_token: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
