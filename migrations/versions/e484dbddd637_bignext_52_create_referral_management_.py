"""BIGNEXT-52 create referral management and reward tables

Revision ID: e484dbddd637
Revises: 20261127_0002
Create Date: 2026-11-29 00:13:20.837913
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "e484dbddd637"
down_revision: Union[str, Sequence[str], None] = "20261127_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Create referral codes table.
    op.create_table(
        "referral_codes",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("referral_code", sa.String(length=32), nullable=False),
        sa.Column(
            "is_active",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_referral_codes_user_id_users",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "referral_code",
            name="uq_referral_codes_referral_code",
        ),
        sa.UniqueConstraint(
            "user_id",
            name="uq_referral_codes_user_id",
        ),
    )

    # Create referrals table.
    op.create_table(
        "referrals",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("referrer_user_id", sa.UUID(), nullable=False),
        sa.Column("referred_user_id", sa.UUID(), nullable=False),
        sa.Column("referral_code", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "qualified_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'registered', "
            "'qualified', 'rewarded', 'rejected')",
            name="ck_referrals_status",
        ),
        sa.CheckConstraint(
            "status NOT IN ('qualified', 'rewarded') "
            "OR qualified_at IS NOT NULL",
            name="ck_referrals_qualification_timestamp",
        ),
        sa.CheckConstraint(
            "referrer_user_id <> referred_user_id",
            name="ck_referrals_no_self_referral",
        ),
        sa.ForeignKeyConstraint(
            ["referral_code"],
            ["referral_codes.referral_code"],
            name="fk_referrals_referral_code",
        ),
        sa.ForeignKeyConstraint(
            ["referred_user_id"],
            ["users.id"],
            name="fk_referrals_referred_user_id_users",
        ),
        sa.ForeignKeyConstraint(
            ["referrer_user_id"],
            ["users.id"],
            name="fk_referrals_referrer_user_id_users",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "referred_user_id",
            name="uq_referrals_referred_user_id",
        ),
    )

    op.create_index(
        "ix_referrals_referral_code",
        "referrals",
        ["referral_code"],
        unique=False,
    )

    op.create_index(
        "ix_referrals_referrer_created",
        "referrals",
        ["referrer_user_id", "created_at"],
        unique=False,
    )

    op.create_index(
        "ix_referrals_status",
        "referrals",
        ["status"],
        unique=False,
    )

    # Create referral rewards table.
    op.create_table(
        "referral_rewards",
        sa.Column(
            "id",
            sa.UUID(),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("referral_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("coins", sa.BigInteger(), nullable=False),
        sa.Column("reward_type", sa.String(length=20), nullable=False),
        sa.Column(
            "status",
            sa.String(length=20),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column(
            "wallet_transaction_id",
            sa.UUID(),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(status = 'credited' AND "
            "wallet_transaction_id IS NOT NULL) OR "
            "(status <> 'credited' AND "
            "wallet_transaction_id IS NULL)",
            name="ck_referral_rewards_transaction_status",
        ),
        sa.CheckConstraint(
            "reward_type IN ('referrer', 'referred')",
            name="ck_referral_rewards_type",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'credited', 'failed')",
            name="ck_referral_rewards_status",
        ),
        sa.CheckConstraint(
            "coins > 0",
            name="ck_referral_rewards_coins_positive",
        ),
        sa.ForeignKeyConstraint(
            ["referral_id"],
            ["referrals.id"],
            name="fk_referral_rewards_referral_id",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name="fk_referral_rewards_user_id",
        ),
        sa.ForeignKeyConstraint(
            ["wallet_transaction_id"],
            ["wallet_transactions.id"],
            name="fk_referral_rewards_wallet_transaction",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "referral_id",
            "reward_type",
            name="uq_referral_rewards_referral_type",
        ),
        sa.UniqueConstraint(
            "wallet_transaction_id",
            name="uq_referral_rewards_wallet_transaction",
        ),
    )

    op.create_index(
        "ix_referral_rewards_status",
        "referral_rewards",
        ["status"],
        unique=False,
    )

    op.create_index(
        "ix_referral_rewards_user_created",
        "referral_rewards",
        ["user_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    # Remove referral rewards first because they reference referrals.
    op.drop_index(
        "ix_referral_rewards_user_created",
        table_name="referral_rewards",
    )

    op.drop_index(
        "ix_referral_rewards_status",
        table_name="referral_rewards",
    )

    op.drop_table("referral_rewards")

    # Remove referrals before referral codes.
    op.drop_index(
        "ix_referrals_status",
        table_name="referrals",
    )

    op.drop_index(
        "ix_referrals_referrer_created",
        table_name="referrals",
    )

    op.drop_index(
        "ix_referrals_referral_code",
        table_name="referrals",
    )

    op.drop_table("referrals")

    op.drop_table("referral_codes")