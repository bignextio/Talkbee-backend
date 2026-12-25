"""Call diagnostic logs uploaded by both phones in a call.

Adds one new table; no existing table or row changes.

Revision ID: 20261225_0001
Revises: 20261224_0001
Create Date: 2026-12-25
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261225_0001"
down_revision: Union[str, Sequence[str], None] = "20261224_0001"
branch_labels = None
depends_on = None


def _in(column, values):
    return f"{column} IN (" + ",".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "call_diagnostic_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "call_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("calls.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False,
        ),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column("session_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("level", sa.String(10), nullable=False),
        sa.Column("category", sa.String(32), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("details", postgresql.JSONB(), nullable=True),
        sa.Column("logged_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False),
        sa.Column("os_version", sa.String(120), nullable=True),
        sa.Column("app_version", sa.String(40), nullable=True),
        sa.Column("device_model", sa.String(120), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False,
            server_default=sa.func.now(),
        ),
        sa.UniqueConstraint("session_id", "seq", name="uq_call_diagnostic_logs_session_seq"),
        sa.CheckConstraint(_in("role", ("caller", "host")), name="ck_call_diagnostic_logs_role"),
        sa.CheckConstraint(
            _in("level", ("debug", "info", "warning", "error")), name="ck_call_diagnostic_logs_level"
        ),
        sa.CheckConstraint(
            _in("platform", ("android", "ios", "other")), name="ck_call_diagnostic_logs_platform"
        ),
        sa.CheckConstraint("seq >= 0", name="ck_call_diagnostic_logs_seq"),
    )
    op.create_index("ix_call_diagnostic_logs_call_time", "call_diagnostic_logs", ["call_id", "logged_at"])
    op.create_index("ix_call_diagnostic_logs_user_created", "call_diagnostic_logs", ["user_id", "created_at"])
    op.create_index("ix_call_diagnostic_logs_created", "call_diagnostic_logs", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_call_diagnostic_logs_created", table_name="call_diagnostic_logs")
    op.drop_index("ix_call_diagnostic_logs_user_created", table_name="call_diagnostic_logs")
    op.drop_index("ix_call_diagnostic_logs_call_time", table_name="call_diagnostic_logs")
    op.drop_table("call_diagnostic_logs")
