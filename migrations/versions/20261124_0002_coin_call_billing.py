"""Add auditable integer coin billing, earnings, and call connection state."""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261124_0002"
down_revision: Union[str, Sequence[str], None] = "20261124_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Preserve the pre-existing wallets and every balance while moving to the
    # requested surrogate UUID key and BIGINT denomination.
    op.add_column("wallets", sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False))
    op.drop_constraint("wallets_pkey", "wallets", type_="primary")
    op.create_primary_key("pk_wallets", "wallets", ["id"])
    op.create_unique_constraint("uq_wallets_user_id", "wallets", ["user_id"])
    op.drop_constraint("ck_wallets_coin_balance_nonnegative", "wallets", type_="check")
    op.alter_column("wallets", "coin_balance", new_column_name="balance_coins", existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=False)
    op.create_check_constraint("ck_wallets_balance_coins_nonnegative", "wallets", "balance_coins >= 0")
    op.add_column("wallets", sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.add_column("wallets", sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_index("ix_wallets_user_id", "wallets", ["user_id"])

    op.create_table(
        "wallet_transactions",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("wallet_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("call_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("transaction_type", sa.String(30), nullable=False),
        sa.Column("amount_coins", sa.BigInteger(), nullable=False),
        sa.Column("balance_before", sa.BigInteger(), nullable=False),
        sa.Column("balance_after", sa.BigInteger(), nullable=False),
        sa.Column("description", sa.String(255), nullable=True),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("transaction_type IN ('debit','credit','refund','purchase')", name="ck_wallet_transactions_type"),
        sa.CheckConstraint("amount_coins > 0", name="ck_wallet_transactions_amount_positive"),
        sa.CheckConstraint("balance_before >= 0 AND balance_after >= 0", name="ck_wallet_transactions_balances_nonnegative"),
        sa.CheckConstraint("(transaction_type = 'debit' AND balance_after = balance_before - amount_coins) OR (transaction_type <> 'debit' AND balance_after = balance_before + amount_coins)", name="ck_wallet_transactions_balance_delta"),
        sa.ForeignKeyConstraint(["wallet_id"], ["wallets.id"], name="fk_wallet_transactions_wallet_id"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_wallet_transactions_user_id"),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], name="fk_wallet_transactions_call_id"),
        sa.PrimaryKeyConstraint("id", name="pk_wallet_transactions"),
        sa.UniqueConstraint("idempotency_key", name="uq_wallet_transactions_idempotency_key"),
    )
    op.create_index("ix_wallet_transactions_user_created", "wallet_transactions", ["user_id", "created_at"])
    op.create_index("ix_wallet_transactions_call_id", "wallet_transactions", ["call_id"])

    op.create_table(
        "host_earnings",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("host_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("call_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("billing_interval", sa.Integer(), nullable=False),
        sa.Column("coins_earned", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(20), server_default="pending", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("billing_interval >= 0", name="ck_host_earnings_interval_nonnegative"),
        sa.CheckConstraint("coins_earned >= 0", name="ck_host_earnings_coins_nonnegative"),
        sa.CheckConstraint("status IN ('pending','available','reversed')", name="ck_host_earnings_status"),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"], name="fk_host_earnings_host_id"),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], name="fk_host_earnings_call_id"),
        sa.PrimaryKeyConstraint("id", name="pk_host_earnings"),
        sa.UniqueConstraint("call_id", "billing_interval", name="uq_host_earnings_call_interval"),
    )
    op.create_index("ix_host_earnings_host_status", "host_earnings", ["host_id", "status"])

    op.create_table(
        "livekit_webhook_events",
        sa.Column("id", sa.String(255), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.PrimaryKeyConstraint("id", name="pk_livekit_webhook_events"),
    )

    # Existing `host_earnings NUMERIC` is a legacy monetary field; preserve it.
    op.alter_column("calls", "coins_charged", existing_type=sa.Integer(), type_=sa.BigInteger(), existing_nullable=False)
    for name, type_ in (
        ("connected_at", sa.DateTime(timezone=True)),
        ("caller_joined_at", sa.DateTime(timezone=True)),
        ("host_joined_at", sa.DateTime(timezone=True)),
        ("last_billed_at", sa.DateTime(timezone=True)),
        ("billing_reconciled_at", sa.DateTime(timezone=True)),
        ("host_earnings_coins", sa.BigInteger()),
        ("platform_revenue_coins", sa.BigInteger()),
        ("termination_requested_at", sa.DateTime(timezone=True)),
        ("termination_reason", sa.String(100)),
        ("termination_completed_at", sa.DateTime(timezone=True)),
    ):
        options = {"server_default": "0", "nullable": False} if name in {"host_earnings_coins", "platform_revenue_coins"} else {"nullable": True}
        op.add_column("calls", sa.Column(name, type_, **options))
    # Preserve existing integer coin totals and initialize a balanced split.
    # The legacy Numeric `host_earnings` column remains untouched.
    op.execute("UPDATE calls SET host_earnings_coins = coins_charged / 2, platform_revenue_coins = coins_charged - (coins_charged / 2)")
    op.create_check_constraint("ck_calls_host_earnings_coins_nonnegative", "calls", "host_earnings_coins >= 0")
    op.create_check_constraint("ck_calls_platform_revenue_coins_nonnegative", "calls", "platform_revenue_coins >= 0")
    op.create_check_constraint("ck_calls_coin_split_balanced", "calls", "coins_charged = host_earnings_coins + platform_revenue_coins")

    # The ledger is append-only. Wallet changes must match a ledger balance pair.
    op.execute("""
        CREATE FUNCTION fn_wallet_transactions_immutable()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'wallet transactions are immutable'
                USING ERRCODE = '23514', CONSTRAINT = 'ck_wallet_transactions_immutable';
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_wallet_transactions_immutable
        BEFORE UPDATE OR DELETE ON wallet_transactions
        FOR EACH ROW EXECUTE FUNCTION fn_wallet_transactions_immutable();
    """)
    op.execute("""
        CREATE FUNCTION fn_wallet_balance_requires_ledger()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.balance_coins <> 0 THEN
                    RAISE EXCEPTION 'new wallets must start with zero coins'
                        USING ERRCODE = '23514', CONSTRAINT = 'ck_wallet_initial_balance_zero';
                END IF;
                RETURN NEW;
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM wallet_transactions wt
                WHERE wt.wallet_id = NEW.id AND wt.user_id = NEW.user_id
                  AND wt.balance_before = OLD.balance_coins
                  AND wt.balance_after = NEW.balance_coins
            ) THEN
                RAISE EXCEPTION 'wallet balance change requires a matching ledger entry'
                    USING ERRCODE = '23514', CONSTRAINT = 'ck_wallet_balance_requires_ledger';
            END IF;
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER trg_wallet_balance_requires_ledger
        BEFORE INSERT OR UPDATE OF balance_coins ON wallets
        FOR EACH ROW EXECUTE FUNCTION fn_wallet_balance_requires_ledger();
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_wallet_balance_requires_ledger ON wallets")
    op.execute("DROP FUNCTION IF EXISTS fn_wallet_balance_requires_ledger()")
    op.execute("DROP TRIGGER IF EXISTS trg_wallet_transactions_immutable ON wallet_transactions")
    op.execute("DROP FUNCTION IF EXISTS fn_wallet_transactions_immutable()")
    op.drop_constraint("ck_calls_coin_split_balanced", "calls", type_="check")
    op.drop_constraint("ck_calls_platform_revenue_coins_nonnegative", "calls", type_="check")
    op.drop_constraint("ck_calls_host_earnings_coins_nonnegative", "calls", type_="check")
    for name in ("termination_completed_at", "termination_reason", "termination_requested_at", "platform_revenue_coins", "host_earnings_coins", "billing_reconciled_at", "last_billed_at", "host_joined_at", "caller_joined_at", "connected_at"):
        op.drop_column("calls", name)
    op.alter_column("calls", "coins_charged", existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=False)
    op.drop_index("ix_host_earnings_host_status", table_name="host_earnings")
    op.drop_table("livekit_webhook_events")
    op.drop_table("host_earnings")
    op.drop_index("ix_wallet_transactions_call_id", table_name="wallet_transactions")
    op.drop_index("ix_wallet_transactions_user_created", table_name="wallet_transactions")
    op.drop_table("wallet_transactions")
    op.drop_index("ix_wallets_user_id", table_name="wallets")
    op.drop_column("wallets", "updated_at")
    op.drop_column("wallets", "created_at")
    op.drop_constraint("ck_wallets_balance_coins_nonnegative", "wallets", type_="check")
    op.alter_column("wallets", "balance_coins", new_column_name="coin_balance", existing_type=sa.BigInteger(), type_=sa.Integer(), existing_nullable=False)
    op.create_check_constraint("ck_wallets_coin_balance_nonnegative", "wallets", "coin_balance >= 0")
    op.drop_constraint("uq_wallets_user_id", "wallets", type_="unique")
    op.drop_constraint("pk_wallets", "wallets", type_="primary")
    op.create_primary_key("wallets_pkey", "wallets", ["user_id"])
    op.drop_column("wallets", "id")
