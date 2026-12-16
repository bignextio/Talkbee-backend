"""Account deletion: user deletion state, codes, events, vault and forfeit ledger type.

Revision ID: 20261217_0001
Revises: 20261216_0001
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261217_0001"
down_revision = "20261216_0001"
branch_labels = None
depends_on = None

OLD_TYPES = "transaction_type IN ('debit','credit','refund','purchase')"
NEW_TYPES = "transaction_type IN ('debit','credit','refund','purchase','forfeit_on_deletion')"
OLD_DELTA = (
    "(transaction_type = 'debit' AND balance_after = balance_before - amount_coins) OR "
    "(transaction_type <> 'debit' AND balance_after = balance_before + amount_coins)"
)
NEW_DELTA = (
    "(transaction_type IN ('debit','forfeit_on_deletion') AND balance_after = balance_before - amount_coins) OR "
    "(transaction_type NOT IN ('debit','forfeit_on_deletion') AND balance_after = balance_before + amount_coins)"
)


def upgrade() -> None:
    op.add_column("users", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("deletion_source", sa.String(20), nullable=True))
    op.add_column("users", sa.Column("purge_after", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("purged_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("users", sa.Column("legal_hold", sa.Boolean(), nullable=False, server_default="false"))
    op.add_column("users", sa.Column("deleted_email_hash", sa.String(64), nullable=True))
    op.add_column(
        "users", sa.Column("restricted_at_deletion", sa.Boolean(), nullable=False, server_default="false"),
    )
    op.create_check_constraint(
        "ck_users_deletion_source", "users",
        "deletion_source IS NULL OR deletion_source IN ('web_otp', 'in_app', 'admin')",
    )
    op.create_check_constraint(
        "ck_users_deleted_inactive", "users",
        "deleted_at IS NULL OR (is_active = false AND purge_after IS NOT NULL)",
    )
    op.create_index(
        "ix_users_purge_due", "users", ["purge_after"],
        postgresql_where=sa.text("deleted_at IS NOT NULL AND purged_at IS NULL"),
    )
    op.create_index("ix_users_deleted_email_hash", "users", ["deleted_email_hash"])

    op.create_table(
        "account_deletion_otps",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_account_deletion_otps_user_id"), nullable=True,
        ),
        sa.Column("email_hash", sa.String(64), nullable=False),
        sa.Column("otp_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts_left", sa.SmallInteger(), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ip", postgresql.INET(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("attempts_left >= 0", name="ck_account_deletion_otps_attempts"),
    )
    op.create_index("ix_account_deletion_otps_user_created", "account_deletion_otps", ["user_id", "created_at"])
    op.create_index("ix_account_deletion_otps_email_hash", "account_deletion_otps", ["email_hash"])

    op.create_table(
        "account_deletion_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_account_deletion_events_user_id"), nullable=False,
        ),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("result", sa.String(30), nullable=False),
        sa.Column("ip", postgresql.INET(), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.Column("details", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "source IN ('web_otp', 'in_app', 'admin')", name="ck_account_deletion_events_source",
        ),
    )
    op.create_index(
        "ix_account_deletion_events_user_created", "account_deletion_events", ["user_id", "created_at"],
    )

    op.create_table(
        "deleted_accounts_vault",
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_deleted_accounts_vault_user_id"), primary_key=True,
        ),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("google_id", sa.String(255), nullable=True),
        sa.Column("name", sa.String(255), nullable=True),
        sa.Column("account_created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    # Restricted table: no default access. The application's own role keeps
    # access as the owner; grant SELECT to an admin role explicitly.
    op.execute("REVOKE ALL ON deleted_accounts_vault FROM PUBLIC")

    op.drop_constraint("ck_wallet_transactions_type", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_type", "wallet_transactions", NEW_TYPES)
    op.drop_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", NEW_DELTA)


def downgrade() -> None:
    # Fails while forfeit_on_deletion ledger rows exist; the ledger is immutable.
    op.drop_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_balance_delta", "wallet_transactions", OLD_DELTA)
    op.drop_constraint("ck_wallet_transactions_type", "wallet_transactions", type_="check")
    op.create_check_constraint("ck_wallet_transactions_type", "wallet_transactions", OLD_TYPES)

    op.drop_table("deleted_accounts_vault")
    op.drop_index("ix_account_deletion_events_user_created", table_name="account_deletion_events")
    op.drop_table("account_deletion_events")
    op.drop_index("ix_account_deletion_otps_email_hash", table_name="account_deletion_otps")
    op.drop_index("ix_account_deletion_otps_user_created", table_name="account_deletion_otps")
    op.drop_table("account_deletion_otps")

    op.drop_index("ix_users_deleted_email_hash", table_name="users")
    op.drop_index("ix_users_purge_due", table_name="users")
    op.drop_constraint("ck_users_deleted_inactive", "users", type_="check")
    op.drop_constraint("ck_users_deletion_source", "users", type_="check")
    for column in (
        "restricted_at_deletion", "deleted_email_hash", "legal_hold", "purged_at", "purge_after",
        "deletion_source", "deleted_at",
    ):
        op.drop_column("users", column)
