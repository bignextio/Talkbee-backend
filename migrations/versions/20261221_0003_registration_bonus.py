"""First-registration bonus coins: campaigns, grants, signup attribution and promo wallet balance.

Revision ID: 20261221_0003
Revises: 20261221_0002
Create Date: 2026-12-21
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261221_0003"
down_revision: Union[str, Sequence[str], None] = "20261221_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_TYPES = "transaction_type IN ('debit','credit','refund','purchase')"
NEW_TYPES = "transaction_type IN ('debit','credit','refund','purchase','registration_bonus','promo_expiry')"
OLD_DELTA = (
    "(transaction_type = 'debit' AND balance_after = balance_before - amount_coins) "
    "OR (transaction_type <> 'debit' AND balance_after = balance_before + amount_coins)"
)
NEW_DELTA = (
    "(transaction_type IN ('debit','promo_expiry') AND balance_after = balance_before - amount_coins) "
    "OR (transaction_type NOT IN ('debit','promo_expiry') AND balance_after = balance_before + amount_coins)"
)


def upgrade() -> None:
    # Promotional part of the wallet balance. Constant defaults add no row rewrite,
    # so the wallet_transactions immutability trigger is not involved.
    op.add_column("wallets", sa.Column("promo_balance_coins", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
    op.create_check_constraint(
        "ck_wallets_promo_balance_within_balance", "wallets",
        "promo_balance_coins >= 0 AND promo_balance_coins <= balance_coins",
    )
    # Promotional balance changes also need their ledger entry.
    op.execute("DROP TRIGGER trg_wallet_balance_requires_ledger ON wallets")
    op.execute(
        "CREATE TRIGGER trg_wallet_balance_requires_ledger "
        "BEFORE INSERT OR UPDATE OF balance_coins, promo_balance_coins ON wallets "
        "FOR EACH ROW EXECUTE FUNCTION fn_wallet_balance_requires_ledger()"
    )
    op.add_column("wallet_transactions", sa.Column("promo_coins", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
    op.create_check_constraint(
        "ck_wallet_transactions_promo_coins", "wallet_transactions",
        "promo_coins >= 0 AND promo_coins <= amount_coins",
    )
    op.drop_constraint("ck_wallet_transactions_type", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_type", "wallet_transactions", NEW_TYPES)
    op.drop_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", NEW_DELTA)

    op.create_table(
        "bonus_campaigns",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("bonus_type", sa.String(30), nullable=False, server_default=sa.text("'registration'")),
        sa.Column("campaign_code", sa.String(40), nullable=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("bonus_coins", sa.Integer(), nullable=False),
        sa.Column("validity_days", sa.Integer(), nullable=False),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_recipients", sa.Integer(), nullable=True),
        sa.Column("max_total_coins", sa.BigInteger(), nullable=True),
        sa.Column("min_app_version", sa.String(20), nullable=True),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("notification_message", sa.String(500), nullable=False),
        sa.Column("recipients_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("coins_distributed", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("bonus_type IN ('registration')", name="ck_bonus_campaigns_type"),
        sa.CheckConstraint("bonus_coins > 0", name="ck_bonus_campaigns_coins_positive"),
        sa.CheckConstraint("validity_days > 0", name="ck_bonus_campaigns_validity_positive"),
        sa.CheckConstraint("max_recipients IS NULL OR max_recipients > 0", name="ck_bonus_campaigns_max_recipients"),
        sa.CheckConstraint("max_total_coins IS NULL OR max_total_coins > 0", name="ck_bonus_campaigns_max_total_coins"),
        sa.CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_bonus_campaigns_dates"),
        sa.CheckConstraint("recipients_count >= 0 AND coins_distributed >= 0", name="ck_bonus_campaigns_counters"),
        sa.UniqueConstraint("bonus_type", "campaign_code", name="uq_bonus_campaigns_type_code"),
    )
    op.create_index(
        "uq_bonus_campaigns_one_default", "bonus_campaigns", ["bonus_type"], unique=True,
        postgresql_where=sa.text("campaign_code IS NULL"),
    )

    op.create_table(
        "bonus_grants",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", name="fk_bonus_grants_user_id_users"), nullable=False),
        sa.Column("wallet_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("wallets.id", name="fk_bonus_grants_wallet_id_wallets"), nullable=False),
        sa.Column("bonus_type", sa.String(30), nullable=False, server_default=sa.text("'registration'")),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("bonus_campaigns.id", name="fk_bonus_grants_campaign_id_bonus_campaigns"), nullable=False),
        sa.Column("attributed_campaign_code", sa.String(40), nullable=True),
        sa.Column("identity_hash", sa.String(64), nullable=True),
        sa.Column("coins_granted", sa.BigInteger(), nullable=False),
        sa.Column("coins_remaining", sa.BigInteger(), nullable=False),
        sa.Column("coins_expired", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("notification_message", sa.String(500), nullable=False),
        sa.Column("wallet_transaction_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("wallet_transactions.id", name="fk_bonus_grants_wallet_transaction_id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("bonus_type IN ('registration')", name="ck_bonus_grants_type"),
        sa.CheckConstraint("coins_granted > 0", name="ck_bonus_grants_coins_positive"),
        sa.CheckConstraint(
            "coins_remaining >= 0 AND coins_expired >= 0 AND coins_remaining + coins_expired <= coins_granted",
            name="ck_bonus_grants_coin_balance",
        ),
        sa.UniqueConstraint("user_id", "bonus_type", name="uq_bonus_grants_user_type"),
        sa.UniqueConstraint("identity_hash", "bonus_type", name="uq_bonus_grants_identity_type"),
        sa.UniqueConstraint("wallet_transaction_id", name="uq_bonus_grants_wallet_transaction"),
    )
    op.create_index("ix_bonus_grants_campaign_created", "bonus_grants", ["campaign_id", "created_at"])
    op.create_index("ix_bonus_grants_created", "bonus_grants", ["created_at"])
    op.create_index(
        "ix_bonus_grants_wallet_open_expiry", "bonus_grants", ["wallet_id", "expires_at"],
        postgresql_where=sa.text("coins_remaining > 0"),
    )
    op.create_index(
        "ix_bonus_grants_open_expiry", "bonus_grants", ["expires_at"],
        postgresql_where=sa.text("coins_remaining > 0"),
    )

    op.create_table(
        "user_signup_attributions",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", name="fk_user_signup_attributions_user_id_users"), primary_key=True),
        sa.Column("campaign_code", sa.String(40), nullable=True),
        sa.Column("source", sa.String(30), nullable=True),
        sa.Column("app_version", sa.String(20), nullable=True),
        sa.Column("bonus_status", sa.String(20), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("bonus_reason", sa.String(40), nullable=True),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("bonus_status IN ('pending','credited','not_eligible')", name="ck_user_signup_attributions_status"),
    )
    op.create_index("ix_user_signup_attributions_code", "user_signup_attributions", ["campaign_code"])
    op.create_index(
        "ix_user_signup_attributions_pending", "user_signup_attributions", ["user_id"],
        postgresql_where=sa.text("bonus_status = 'pending'"),
    )

    # The global default starts disabled: admins switch it on from the dashboard.
    op.execute(sa.text(
        "INSERT INTO bonus_campaigns (bonus_type, campaign_code, name, enabled, bonus_coins, validity_days, "
        "description, notification_message) VALUES ('registration', NULL, 'Global registration bonus', false, "
        "100, 30, 'Welcome to EmoTalker', "
        "'Welcome to EmoTalker! You''ve received {coins} FREE coins for joining us.')"
    ))


def downgrade() -> None:
    # Refuses to run once bonus coins exist: the old constraints cannot describe them.
    op.drop_index("ix_user_signup_attributions_pending", table_name="user_signup_attributions")
    op.drop_index("ix_user_signup_attributions_code", table_name="user_signup_attributions")
    op.drop_table("user_signup_attributions")
    op.drop_index("ix_bonus_grants_open_expiry", table_name="bonus_grants")
    op.drop_index("ix_bonus_grants_wallet_open_expiry", table_name="bonus_grants")
    op.drop_index("ix_bonus_grants_created", table_name="bonus_grants")
    op.drop_index("ix_bonus_grants_campaign_created", table_name="bonus_grants")
    op.drop_table("bonus_grants")
    op.drop_index("uq_bonus_campaigns_one_default", table_name="bonus_campaigns")
    op.drop_table("bonus_campaigns")

    op.drop_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", OLD_DELTA)
    op.drop_constraint("ck_wallet_transactions_type", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_type", "wallet_transactions", OLD_TYPES)
    op.drop_constraint("ck_wallet_transactions_promo_coins", "wallet_transactions", type_="check")
    op.drop_column("wallet_transactions", "promo_coins")
    op.execute("DROP TRIGGER trg_wallet_balance_requires_ledger ON wallets")
    op.execute(
        "CREATE TRIGGER trg_wallet_balance_requires_ledger "
        "BEFORE INSERT OR UPDATE OF balance_coins ON wallets "
        "FOR EACH ROW EXECUTE FUNCTION fn_wallet_balance_requires_ledger()"
    )
    op.drop_constraint("ck_wallets_promo_balance_within_balance", "wallets", type_="check")
    op.drop_column("wallets", "promo_balance_coins")
