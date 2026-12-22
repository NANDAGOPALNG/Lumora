"""add slack channel selections

Revision ID: 7b2d4f6a8c31
Revises: 7a1c3e5b9d20
Create Date: 2026-12-17

Stage 7B (Slack channel selection). Adds one new table and changes nothing
that already exists:

* slack_channel_selections - the channels a user selected for a Slack
  installation. UNIQUE(installation_id, channel_id); installation_id cascades
  on delete, so disconnecting Slack (or deleting the workspace) removes the
  selections. Holds channel metadata only, never messages or credentials.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "7b2d4f6a8c31"
down_revision = "7a1c3e5b9d20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slack_channel_selections",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("channel_id", sa.String(length=32), nullable=False),
        sa.Column("name", sa.String(length=512), nullable=False),
        sa.Column("is_private", sa.Boolean(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=True),
        sa.Column("purpose", sa.Text(), nullable=True),
        sa.Column("num_members", sa.Integer(), nullable=True),
        sa.Column("is_archived", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(["installation_id"], ["slack_installations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "installation_id", "channel_id", name="uq_slack_channel_installation_channel"
        ),
    )
    op.create_index(
        "ix_slack_channel_selections_installation_id",
        "slack_channel_selections",
        ["installation_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_slack_channel_selections_installation_id", table_name="slack_channel_selections"
    )
    op.drop_table("slack_channel_selections")
