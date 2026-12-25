"""Push notifications sent from the admin panel.

Adds one new table; no existing table or row changes.

Revision ID: 20261225_0002
Revises: 20261225_0001
Create Date: 2026-12-25
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261225_0002"
down_revision: Union[str, Sequence[str], None] = "20261225_0001"
branch_labels = None
depends_on = None


def _in(column, values):
    return f"{column} IN (" + ",".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "push_broadcasts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("title", sa.String(65), nullable=False),
        sa.Column("body", sa.String(240), nullable=False),
        sa.Column("link", sa.String(120)),
        sa.Column("audience", sa.String(16), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False, server_default="all"),
        sa.Column("target_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("status", sa.String(10), nullable=False, server_default="sending"),
        sa.Column("user_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("device_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("sent_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("failed_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("dead_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("error", sa.Text),
        sa.Column(
            "created_by_admin_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="SET NULL")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(_in("audience", ("everyone", "hosts", "callers", "user")), name="ck_push_broadcasts_audience"),
        sa.CheckConstraint(_in("platform", ("all", "android", "ios")), name="ck_push_broadcasts_platform"),
        sa.CheckConstraint(_in("status", ("sending", "sent", "failed")), name="ck_push_broadcasts_status"),
        sa.CheckConstraint("audience <> 'user' OR target_user_id IS NOT NULL", name="ck_push_broadcasts_user_target"),
    )
    op.create_index("ix_push_broadcasts_created", "push_broadcasts", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_push_broadcasts_created", table_name="push_broadcasts")
    op.drop_table("push_broadcasts")
