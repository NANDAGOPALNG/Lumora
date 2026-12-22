"""add slack sync runs

Revision ID: 7c3e5a7b9d42
Revises: 7b2d4f6a8c31
Create Date: 2026-12-18

Stage 7C (Slack message import). Adds one new table and changes nothing that
already exists: imported threads are ordinary rows in `documents` (identified
by the existing connector_id + source_id columns), so no documents/chunks
change is needed.

* slack_sync_runs - one row per import run: status, heartbeat, counters and
  per-channel result codes (never message text or credentials). A partial
  unique index allows at most one queued/running run per installation.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision = "7c3e5a7b9d42"
down_revision = "7b2d4f6a8c31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "slack_sync_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("installation_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("workspace_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("channels_total", sa.Integer(), nullable=False),
        sa.Column("channels_completed", sa.Integer(), nullable=False),
        sa.Column("channels_failed", sa.Integer(), nullable=False),
        sa.Column("threads_added", sa.Integer(), nullable=False),
        sa.Column("threads_updated", sa.Integer(), nullable=False),
        sa.Column("threads_unchanged", sa.Integer(), nullable=False),
        sa.Column("threads_skipped", sa.Integer(), nullable=False),
        sa.Column("threads_failed", sa.Integer(), nullable=False),
        sa.Column("messages_seen", sa.Integer(), nullable=False),
        sa.Column("documents_deleted", sa.Integer(), nullable=False),
        sa.Column("channel_results", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.ForeignKeyConstraint(["installation_id"], ["slack_installations.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_slack_sync_runs_installation_id", "slack_sync_runs", ["installation_id"])
    op.create_index(
        "uq_slack_sync_runs_one_active",
        "slack_sync_runs",
        ["installation_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.drop_index("uq_slack_sync_runs_one_active", table_name="slack_sync_runs")
    op.drop_index("ix_slack_sync_runs_installation_id", table_name="slack_sync_runs")
    op.drop_table("slack_sync_runs")
