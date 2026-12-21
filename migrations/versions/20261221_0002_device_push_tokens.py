"""Add device_push_tokens for incoming-call pushes while the app is closed.

Revision ID: 20261221_0002
Revises: 20261221_0001
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261221_0002"
down_revision: Union[str, Sequence[str], None] = "20261221_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "device_push_tokens",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("token", sa.String(4096), nullable=False),
        sa.Column("app_version", sa.String(40)),
        sa.Column("failure_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("platform IN ('android', 'ios')", name="ck_device_push_tokens_platform"),
        sa.CheckConstraint("kind IN ('fcm', 'voip')", name="ck_device_push_tokens_kind"),
        sa.CheckConstraint("kind <> 'voip' OR platform = 'ios'", name="ck_device_push_tokens_voip_ios"),
    )
    op.create_index("uq_device_push_tokens_kind_token", "device_push_tokens", ["kind", "token"], unique=True)
    op.create_index("ix_device_push_tokens_user", "device_push_tokens", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_device_push_tokens_user", table_name="device_push_tokens")
    op.drop_index("uq_device_push_tokens_kind_token", table_name="device_push_tokens")
    op.drop_table("device_push_tokens")
