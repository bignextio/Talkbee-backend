"""Bank account verifications via Cashfree Reverse Penny Drop.

New table (upi_verifications is the separate UPI penny-drop flow), and
host_payouts.bank_verification_id for payouts to an RPD-verified account.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261223_0002"
down_revision: Union[str, Sequence[str], None] = "20261223_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bank_verifications",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("verification_id", sa.String(50), nullable=False),
        sa.Column("ref_id", sa.String(20)),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'CREATED'")),
        sa.Column("reversal_status", sa.String(30)),
        sa.Column("bank_account_encrypted", sa.LargeBinary()),
        sa.Column("masked_bank_account", sa.String(40)),
        sa.Column("ifsc", sa.String(11)),
        sa.Column("upi", sa.String(255)),
        sa.Column("name_at_bank", sa.String(200)),
        sa.Column("account_type", sa.String(30)),
        sa.Column("utr", sa.String(40)),
        sa.Column("name_match_score", sa.String(10)),
        sa.Column("name_match_result", sa.String(40)),
        sa.Column("added_on", sa.DateTime(timezone=True)),
        sa.Column("processed_on", sa.DateTime(timezone=True)),
        sa.Column("penny_collected_on", sa.DateTime(timezone=True)),
        sa.Column("payment_links", postgresql.JSONB()),
        sa.Column("valid_until", sa.DateTime(timezone=True)),
        sa.Column("last_checked_at", sa.DateTime(timezone=True)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("environment", sa.String(20), nullable=False),
        sa.Column("provider", sa.String(20), nullable=False, server_default=sa.text("'cashfree'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("verification_id", name="uq_bank_verifications_verification_id"),
        sa.UniqueConstraint("ref_id", name="uq_bank_verifications_ref_id"),
        sa.CheckConstraint("status IN ('CREATED', 'SUCCESS', 'FAILURE', 'EXPIRED')", name="ck_bank_verifications_status"),
        sa.CheckConstraint(
            "reversal_status IS NULL OR reversal_status IN "
            "('TRANSFER_INITIATED', 'TRANSFER_SUCCESS', 'PENDING', 'FAILED')",
            name="ck_bank_verifications_reversal_status",
        ),
        sa.CheckConstraint("verification_id ~ '^[A-Za-z0-9._-]{1,50}$'", name="ck_bank_verifications_verification_id"),
        sa.CheckConstraint("ref_id IS NULL OR ref_id ~ '^[0-9]{1,20}$'", name="ck_bank_verifications_ref_id"),
        sa.CheckConstraint(
            "(bank_account_encrypted IS NULL) = (masked_bank_account IS NULL)",
            name="ck_bank_verifications_account_pair",
        ),
    )
    op.create_index("ix_bank_verifications_user_created", "bank_verifications", ["user_id", "created_at"])
    op.create_index("ix_bank_verifications_status_created", "bank_verifications", ["status", "created_at"])
    op.create_index("uq_bank_verifications_user_open", "bank_verifications", ["user_id"], unique=True,
                    postgresql_where=sa.text("status = 'CREATED'"))
    op.add_column("host_payouts", sa.Column("bank_verification_id", postgresql.UUID(as_uuid=True)))
    op.create_foreign_key("fk_host_payouts_bank_verification_id", "host_payouts", "bank_verifications",
                          ["bank_verification_id"], ["id"], ondelete="SET NULL")


def downgrade() -> None:
    op.drop_constraint("fk_host_payouts_bank_verification_id", "host_payouts", type_="foreignkey")
    op.drop_column("host_payouts", "bank_verification_id")
    op.drop_index("uq_bank_verifications_user_open", table_name="bank_verifications")
    op.drop_index("ix_bank_verifications_status_created", table_name="bank_verifications")
    op.drop_index("ix_bank_verifications_user_created", table_name="bank_verifications")
    op.drop_table("bank_verifications")
