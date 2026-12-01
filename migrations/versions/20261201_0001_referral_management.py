"""Referral codes, attribution, reward audit records, and signup eligibility."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

revision = "20261201_0001"
down_revision = "20261127_0003"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("referral_claim_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "referral_codes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("referral_code", sa.String(10), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("user_id", name="uq_referral_codes_user"),
        sa.UniqueConstraint("referral_code", name="uq_referral_codes_code"),
        sa.CheckConstraint("referral_code ~ '^[A-Z0-9]{10}$'", name="ck_referral_codes_format"),
    )
    op.create_table(
        "referrals",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("referrer_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("referred_user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("referral_code", sa.String(10), sa.ForeignKey("referral_codes.referral_code"), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="registered"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("qualified_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("referred_user_id", name="uq_referrals_referred_user"),
        sa.CheckConstraint("referrer_user_id <> referred_user_id", name="ck_referrals_not_self"),
        sa.CheckConstraint("status IN ('pending','registered','qualified','rewarded','rejected')", name="ck_referrals_status"),
    )
    op.create_index("ix_referrals_referrer_created", "referrals", ["referrer_user_id", "created_at"])
    op.create_table(
        "referral_rewards",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("referral_id", UUID(as_uuid=True), sa.ForeignKey("referrals.id"), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("coins", sa.BigInteger(), nullable=False),
        sa.Column("reward_type", sa.String(20), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("wallet_transaction_id", UUID(as_uuid=True), sa.ForeignKey("wallet_transactions.id")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("referral_id", "reward_type", name="uq_referral_rewards_role"),
        sa.UniqueConstraint("wallet_transaction_id", name="uq_referral_rewards_transaction"),
        sa.CheckConstraint("coins > 0", name="ck_referral_rewards_coins_positive"),
        sa.CheckConstraint("reward_type IN ('referrer','referred')", name="ck_referral_rewards_type"),
        sa.CheckConstraint("status IN ('pending','credited','rejected')", name="ck_referral_rewards_status"),
        sa.CheckConstraint("(status = 'credited') = (wallet_transaction_id IS NOT NULL)", name="ck_referral_rewards_credited_transaction"),
    )
    op.create_index("ix_referral_rewards_user_created", "referral_rewards", ["user_id", "created_at"])
    # Existing accounts get a shareable code, but no new-user claim entitlement.
    # A database trigger covers every future insertion, not just Google signup.
    op.execute("""
        CREATE FUNCTION fn_ensure_referral_code(owner_id uuid) RETURNS void
        LANGUAGE plpgsql AS $$
        BEGIN
            LOOP
                INSERT INTO referral_codes (user_id, referral_code)
                VALUES (owner_id, upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 10)))
                ON CONFLICT DO NOTHING;
                EXIT WHEN EXISTS (SELECT 1 FROM referral_codes WHERE user_id = owner_id);
            END LOOP;
        END;
        $$;
    """)
    op.execute("SELECT fn_ensure_referral_code(id) FROM users")
    op.execute("""
        CREATE FUNCTION fn_user_referral_code() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM fn_ensure_referral_code(NEW.id);
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_user_referral_code AFTER INSERT ON users
        FOR EACH ROW EXECUTE FUNCTION fn_user_referral_code();
    """)
    op.execute("""
        CREATE FUNCTION fn_validate_referral() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM referral_codes
                WHERE referral_code = NEW.referral_code AND user_id = NEW.referrer_user_id) THEN
                RAISE EXCEPTION 'referral code must belong to referrer' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_validate_referral BEFORE INSERT OR UPDATE ON referrals
        FOR EACH ROW EXECUTE FUNCTION fn_validate_referral();
    """)


def downgrade():
    op.execute("DROP TRIGGER trg_user_referral_code ON users")
    op.execute("DROP FUNCTION fn_user_referral_code()")
    op.execute("DROP FUNCTION fn_ensure_referral_code(uuid)")
    op.execute("DROP TRIGGER trg_validate_referral ON referrals")
    op.execute("DROP FUNCTION fn_validate_referral()")
    op.drop_table("referral_rewards")
    op.drop_table("referrals")
    op.drop_table("referral_codes")
    op.drop_column("users", "referral_claim_expires_at")
