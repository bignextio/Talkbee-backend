"""Host earnings in rupees with a hold period, and host_payouts.

Revision ID: 20261221_0001
Revises: 20261218_0003
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261221_0001"
down_revision: Union[str, Sequence[str], None] = "20261218_0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Values in force when this migration was written: 1 coin = Rs 1 and a
# 7-day hold. Existing rows are backfilled with them once.
LEGACY_COIN_VALUE_PAISE = 100
LEGACY_HOLD_DAYS = 7


def upgrade() -> None:
    op.add_column("host_earnings", sa.Column("amount_paise", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
    op.add_column(
        "host_earnings",
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.execute(
        f"UPDATE host_earnings SET amount_paise = coins_earned * {LEGACY_COIN_VALUE_PAISE}, "
        f"available_at = created_at + interval '{LEGACY_HOLD_DAYS} days'"
    )
    op.create_check_constraint("ck_host_earnings_amount_paise_nonnegative", "host_earnings", "amount_paise >= 0")
    op.create_index("ix_host_earnings_host_available_at", "host_earnings", ["host_id", "available_at"])

    op.create_table(
        "host_payouts",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("host_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("hosts.id", name="fk_host_payouts_host_id"), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", name="fk_host_payouts_user_id"), nullable=False),
        sa.Column("transfer_id", sa.String(40), nullable=False, unique=True),
        sa.Column("amount_paise", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default=sa.text("'INR'")),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'PENDING_APPROVAL'")),
        sa.Column(
            "upi_verification_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("upi_verifications.id", name="fk_host_payouts_upi_verification_id", ondelete="SET NULL"),
        ),
        sa.Column("vpa", sa.String(255), nullable=False),
        sa.Column("beneficiary_name", sa.String(100), nullable=False),
        sa.Column("environment", sa.String(20), nullable=False),
        sa.Column("cf_transfer_id", sa.String(64)),
        sa.Column("provider_status", sa.String(40)),
        sa.Column("provider_status_code", sa.String(64)),
        sa.Column("utr", sa.String(64)),
        sa.Column("failure_reason", sa.String(100)),
        sa.Column(
            "reviewed_by_admin_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", name="fk_host_payouts_reviewed_by_admin_id"),
        ),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column("rejection_reason", sa.String(500)),
        sa.Column("processing_started_at", sa.DateTime(timezone=True)),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount_paise > 0", name="ck_host_payouts_amount_positive"),
        sa.CheckConstraint(
            "status IN ('PENDING_APPROVAL','PROCESSING','PAID','FAILED','REJECTED','CANCELLED','REVERSED')",
            name="ck_host_payouts_status",
        ),
    )
    op.create_index("ix_host_payouts_host_created", "host_payouts", ["host_id", "created_at"])
    op.create_index("ix_host_payouts_status_created", "host_payouts", ["status", "created_at"])
    op.create_index(
        "uq_host_payouts_one_open_per_host",
        "host_payouts",
        ["host_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('PENDING_APPROVAL','PROCESSING')"),
    )


def downgrade() -> None:
    op.drop_index("uq_host_payouts_one_open_per_host", table_name="host_payouts")
    op.drop_index("ix_host_payouts_status_created", table_name="host_payouts")
    op.drop_index("ix_host_payouts_host_created", table_name="host_payouts")
    op.drop_table("host_payouts")
    op.drop_index("ix_host_earnings_host_available_at", table_name="host_earnings")
    op.drop_constraint("ck_host_earnings_amount_paise_nonnegative", "host_earnings", type_="check")
    op.drop_column("host_earnings", "available_at")
    op.drop_column("host_earnings", "amount_paise")
