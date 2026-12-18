"""Add pan_documents: encrypted DigiLocker PAN PDFs of verified hosts.

Revision ID: 20261218_0003
Revises: 20261218_0002
Create Date: 2026-12-18
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261218_0003"
down_revision: Union[str, Sequence[str], None] = "20261218_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "pan_documents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column(
            "pan_verification_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("pan_verifications.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("content_type", sa.String(50), nullable=False),
        sa.Column("content_encrypted", sa.LargeBinary(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("size_bytes > 0", name="ck_pan_documents_size"),
    )
    op.create_index("ix_pan_documents_user_created", "pan_documents", ["user_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_pan_documents_user_created", table_name="pan_documents")
    op.drop_table("pan_documents")
