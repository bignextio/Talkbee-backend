"""create host ratings

Revision ID: 737d233ea721
Revises: 20261201_0001
Create Date: 2026-12-01 13:57:40.020974
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = '737d233ea721'
down_revision: Union[str, Sequence[str], None] = '20261201_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "host_ratings",
        sa.Column(
            "id", postgresql.UUID(as_uuid=True), primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("call_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("host_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("review", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], name="fk_host_ratings_call_id_calls"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], name="fk_host_ratings_user_id_users"),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"], name="fk_host_ratings_host_id_hosts"),
        sa.CheckConstraint("rating BETWEEN 1 AND 5", name="ck_host_ratings_rating_range"),
        # PostgreSQL creates a unique call_id index for this constraint, covering
        # both call lookups and duplicate prevention without a redundant index.
        sa.UniqueConstraint("call_id", name="uq_host_ratings_call_id"),
    )
    op.create_index("ix_host_ratings_host_id", "host_ratings", ["host_id"])
    op.create_index("ix_host_ratings_user_id", "host_ratings", ["user_id"])
    op.execute("""
        CREATE FUNCTION fn_host_ratings_updated_at() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.updated_at = clock_timestamp();
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_host_ratings_updated_at BEFORE UPDATE ON host_ratings
        FOR EACH ROW EXECUTE FUNCTION fn_host_ratings_updated_at();
    """)


def downgrade() -> None:
    op.drop_table("host_ratings")
    op.execute("DROP FUNCTION fn_host_ratings_updated_at()")
