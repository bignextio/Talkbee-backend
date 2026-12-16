"""account deletion: one-time codes, audit events, rate limits and soft-delete columns

Revision ID: 20261216_0002
Revises: 20261216_0001
Create Date: 2026-12-16
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261216_0002"
down_revision: Union[str, Sequence[str], None] = "20261216_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("deletion_source", sa.String(20), nullable=True))
    op.add_column("users", sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("legal_hold", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_index("ix_users_purge_after", "users", ["purge_after"], postgresql_where=sa.text("purge_after IS NOT NULL"))

    uuid_pk = lambda: sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"))  # noqa: E731

    op.create_table(
        "account_deletion_otps",
        uuid_pk(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", name="fk_account_deletion_otps_user_id"), nullable=False),
        sa.Column("email_hash", sa.String(64), nullable=False),
        sa.Column("otp_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts_left", sa.SmallInteger(), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
    )
    op.create_index("ix_account_deletion_otps_user_id", "account_deletion_otps", ["user_id"])
    op.create_index("ix_account_deletion_otps_email_hash", "account_deletion_otps", ["email_hash"])

    op.create_table(
        "account_deletion_events",
        uuid_pk(),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("email_hash", sa.String(64), nullable=True),
        sa.Column("event", sa.String(40), nullable=False),
        sa.Column("source", sa.String(20), nullable=True),
        sa.Column("ip", sa.String(64), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_account_deletion_events_user_id", "account_deletion_events", ["user_id"])

    op.create_table(
        "account_deletion_rate_hits",
        uuid_pk(),
        sa.Column("key", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_account_deletion_rate_hits_key_created", "account_deletion_rate_hits", ["key", "created_at"])


def downgrade() -> None:
    op.drop_table("account_deletion_rate_hits")
    op.drop_table("account_deletion_events")
    op.drop_table("account_deletion_otps")
    op.drop_index("ix_users_purge_after", table_name="users")
    for column in ("legal_hold", "purge_after", "deletion_source", "deleted_at"):
        op.drop_column("users", column)
