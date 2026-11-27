"""create calls table and lifecycle enforcement

Revision ID: 20261118_0001
Revises: 1bd46815b90e
Create Date: 2026-11-18
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "20261118_0001"
down_revision: Union[str, Sequence[str], None] = "1bd46815b90e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "calls",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("caller_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("host_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("room_name", sa.String(length=255), nullable=False),
        sa.Column("call_type", sa.String(length=20), nullable=False),
        sa.Column(
            "status",
            sa.String(length=30),
            server_default=sa.text("'initiated'"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "duration_seconds",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column("coins_per_minute", sa.Integer(), nullable=False),
        sa.Column(
            "coins_charged",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "host_earnings",
            sa.Numeric(12, 2),
            server_default=sa.text("0.00"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "call_type IN ('audio', 'video')", name="ck_calls_call_type"
        ),
        sa.CheckConstraint(
            "status IN ('initiated', 'ringing', 'accepted', 'rejected', "
            "'ended', 'failed', 'cancelled')",
            name="ck_calls_status",
        ),
        sa.CheckConstraint("duration_seconds >= 0", name="ck_calls_duration_nonnegative"),
        sa.CheckConstraint("coins_per_minute > 0", name="ck_calls_coins_per_minute_positive"),
        sa.CheckConstraint("coins_charged >= 0", name="ck_calls_coins_charged_nonnegative"),
        sa.CheckConstraint("host_earnings >= 0", name="ck_calls_host_earnings_nonnegative"),
        sa.ForeignKeyConstraint(
            ["caller_id"],
            ["users.id"],
            name="fk_calls_caller_id_users",
        ),
        sa.ForeignKeyConstraint(
            ["host_id"],
            ["hosts.id"],
            name="fk_calls_host_id_hosts",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_calls"),
        sa.UniqueConstraint("room_name", name="uq_calls_room_name"),
    )
    op.create_index("ix_calls_caller_id", "calls", ["caller_id"], unique=False)
    op.create_index("ix_calls_host_id", "calls", ["host_id"], unique=False)
    op.create_index("ix_calls_status", "calls", ["status"], unique=False)
    op.create_index("ix_calls_created_at", "calls", ["created_at"], unique=False)

    op.execute(
        """
        CREATE FUNCTION fn_calls_validate_parties()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM hosts
                WHERE id = NEW.host_id AND user_id = NEW.caller_id
            ) THEN
                RAISE EXCEPTION 'caller cannot call their own host profile'
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_calls_caller_not_host_user';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_calls_validate_parties
        BEFORE INSERT OR UPDATE OF caller_id, host_id ON calls
        FOR EACH ROW EXECUTE FUNCTION fn_calls_validate_parties();
        """
    )
    op.execute(
        """
        CREATE FUNCTION fn_calls_validate_status_transition()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF NEW.status IS DISTINCT FROM OLD.status AND NOT (
                (OLD.status = 'initiated' AND NEW.status IN ('ringing', 'cancelled', 'failed')) OR
                (OLD.status = 'ringing' AND NEW.status IN (
                    'accepted', 'rejected', 'cancelled', 'failed'
                )) OR
                (OLD.status = 'accepted' AND NEW.status IN ('ended', 'failed'))
            ) THEN
                RAISE EXCEPTION 'invalid call status transition: % -> %', OLD.status, NEW.status
                    USING ERRCODE = '23514',
                          CONSTRAINT = 'ck_calls_status_transition';
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_calls_validate_status_transition
        BEFORE UPDATE OF status ON calls
        FOR EACH ROW EXECUTE FUNCTION fn_calls_validate_status_transition();
        """
    )
    op.execute(
        """
        CREATE FUNCTION fn_calls_set_updated_at()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_calls_set_updated_at
        BEFORE UPDATE ON calls
        FOR EACH ROW EXECUTE FUNCTION fn_calls_set_updated_at();
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_calls_set_updated_at ON calls")
    op.execute(
        "DROP TRIGGER IF EXISTS trg_calls_validate_status_transition ON calls"
    )
    op.execute("DROP TRIGGER IF EXISTS trg_calls_validate_parties ON calls")
    op.execute("DROP FUNCTION IF EXISTS fn_calls_set_updated_at()")
    op.execute("DROP FUNCTION IF EXISTS fn_calls_validate_status_transition()")
    op.execute("DROP FUNCTION IF EXISTS fn_calls_validate_parties()")
    op.drop_index("ix_calls_created_at", table_name="calls")
    op.drop_index("ix_calls_status", table_name="calls")
    op.drop_index("ix_calls_host_id", table_name="calls")
    op.drop_index("ix_calls_caller_id", table_name="calls")
    op.drop_table("calls")
