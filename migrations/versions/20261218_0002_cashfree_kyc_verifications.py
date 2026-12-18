"""Add PAN and UPI verification tables (Cashfree Secure ID).

Revision ID: 20261218_0002
Revises: 61606e2aa79a
Create Date: 2026-12-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261218_0002"
down_revision: Union[str, Sequence[str], None] = "61606e2aa79a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

PAN_STATUSES = "('PENDING', 'VERIFIED', 'INVALID', 'FAILED', 'EXPIRED', 'CANCELLED')"
UPI_STATUSES = "('PENDING', 'VALID', 'INVALID', 'ACCOUNT_BLOCKED', 'FAILED', 'EXPIRED')"
NAME_RESULTS = "('EXACT_MATCH', 'MATCH', 'PARTIAL_MATCH', 'NO_MATCH', 'UNAVAILABLE')"


def _common_columns() -> list[sa.Column]:
    return [
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("verification_id", sa.String(50), nullable=False, unique=True),
        sa.Column("verification_status", sa.String(20), nullable=False),
        sa.Column("provider_status", sa.String(40)),
        sa.Column("name_match_score", sa.Integer()),
        sa.Column("name_match_result", sa.String(20)),
        sa.Column("provider_name_match_score", sa.String(10)),
        sa.Column("provider_name_match_result", sa.String(40)),
        sa.Column("reference_id", sa.BigInteger()),
        sa.Column("provider_response", postgresql.JSONB()),
        sa.Column("provider", sa.String(20), nullable=False, server_default=sa.text("'cashfree'")),
        sa.Column("environment", sa.String(20), nullable=False),
        sa.Column("consent_given", sa.Boolean(), nullable=False),
        sa.Column("consent_timestamp", sa.DateTime(timezone=True), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column("error_message", sa.String(255)),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())

    if "pan_verifications" not in existing:
        op.create_table(
            "pan_verifications",
            *_common_columns(),
            sa.Column("verification_method", sa.String(20), nullable=False),
            sa.Column("customer_name", sa.String(100)),
            sa.Column("pan_encrypted", sa.LargeBinary()),
            sa.Column("pan_hash", sa.String(64)),
            sa.Column("masked_pan", sa.String(10)),
            sa.Column("registered_name", sa.String(200)),
            sa.Column("category", sa.String(40)),
            sa.Column("aadhaar_linked", sa.Boolean()),
            sa.Column("authorization_url", sa.Text()),
            sa.CheckConstraint(f"verification_status IN {PAN_STATUSES}", name="ck_pan_verifications_status"),
            sa.CheckConstraint("verification_method IN ('DIRECT', 'DIGILOCKER')", name="ck_pan_verifications_method"),
            sa.CheckConstraint(
                f"name_match_result IS NULL OR name_match_result IN {NAME_RESULTS}",
                name="ck_pan_verifications_name_match_result",
            ),
            sa.CheckConstraint("consent_given", name="ck_pan_verifications_consent"),
            sa.CheckConstraint("(pan_encrypted IS NULL) = (pan_hash IS NULL)", name="ck_pan_verifications_pan_pair"),
        )
        op.create_index("ix_pan_verifications_user_created", "pan_verifications", ["user_id", "created_at"])
        op.create_index("ix_pan_verifications_pan_hash", "pan_verifications", ["pan_hash"])
        op.create_index(
            "uq_pan_verifications_user_pending_direct",
            "pan_verifications",
            ["user_id"],
            unique=True,
            postgresql_where=sa.text("verification_status = 'PENDING' AND verification_method = 'DIRECT'"),
        )

    if "upi_verifications" not in existing:
        op.create_table(
            "upi_verifications",
            *_common_columns(),
            sa.Column("merchant_user_id", sa.String(100), nullable=False),
            sa.Column("vpa", sa.String(255), nullable=False),
            sa.Column("customer_name", sa.String(100), nullable=False),
            sa.Column("name_at_bank", sa.String(200)),
            sa.Column("ifsc", sa.String(11)),
            sa.Column("bank_account_encrypted", sa.LargeBinary()),
            sa.Column("masked_bank_account", sa.String(40)),
            sa.Column("bank_name", sa.String(120)),
            sa.Column("bank_branch", sa.String(120)),
            sa.Column("bank_city", sa.String(80)),
            sa.Column("bank_state", sa.String(80)),
            sa.Column("utr", sa.String(40)),
            sa.Column("consent_purpose", sa.String(100), nullable=False),
            sa.CheckConstraint(f"verification_status IN {UPI_STATUSES}", name="ck_upi_verifications_status"),
            sa.CheckConstraint(
                f"name_match_result IS NULL OR name_match_result IN {NAME_RESULTS}",
                name="ck_upi_verifications_name_match_result",
            ),
            sa.CheckConstraint("consent_given", name="ck_upi_verifications_consent"),
        )
        op.create_index("ix_upi_verifications_user_created", "upi_verifications", ["user_id", "created_at"])
        op.create_index("ix_upi_verifications_user_vpa", "upi_verifications", ["user_id", "vpa"])
        op.create_index(
            "uq_upi_verifications_user_pending",
            "upi_verifications",
            ["user_id"],
            unique=True,
            postgresql_where=sa.text("verification_status = 'PENDING'"),
        )


def downgrade() -> None:
    op.drop_table("upi_verifications")
    op.drop_table("pan_verifications")
