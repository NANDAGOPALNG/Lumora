import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class SlackChannelSelection(Base):
    """A Slack channel the user chose to use with Lumora (Stage 7B).

    Only *selected* channels are stored, never every discovered one. The
    metadata is what Slack reported at the last save, never what the browser
    sent. Nothing here is a message: selecting a channel imports nothing.
    Stage 7C reads these rows to decide what to sync.

    Ownership is through `installation_id`, which belongs to exactly one
    Lumora workspace (slack_installations.workspace_id is UNIQUE), so a
    selection can never be seen from another workspace. Deleting the
    installation (disconnect, connector delete, workspace delete) cascades.
    """

    __tablename__ = "slack_channel_selections"
    __table_args__ = (
        UniqueConstraint("installation_id", "channel_id", name="uq_slack_channel_installation_channel"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    installation_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("slack_installations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel_id: Mapped[str] = mapped_column(String(32), nullable=False)
    name: Mapped[str] = mapped_column(String(512), nullable=False)
    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    topic: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    num_members: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Always False today (archived channels cannot be selected); kept so
    # Stage 7C can mark a channel archived without a schema change.
    is_archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
