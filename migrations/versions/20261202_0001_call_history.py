"""Persist terminal call history snapshots."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261202_0001"
down_revision = "737d233ea721"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "call_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("call_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("caller_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("host_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("call_type", sa.String(20), nullable=False),
        sa.Column("call_status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("duration_seconds", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("call_type IN ('audio', 'video')", name="ck_call_history_call_type"),
        sa.CheckConstraint("call_status IN ('completed', 'missed', 'rejected', 'cancelled', 'failed')", name="ck_call_history_call_status"),
        sa.CheckConstraint("duration_seconds >= 0", name="ck_call_history_duration_nonnegative"),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], name="fk_call_history_call_id_calls", ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["caller_id"], ["users.id"], name="fk_call_history_caller_id_users"),
        sa.ForeignKeyConstraint(["host_id"], ["hosts.id"], name="fk_call_history_host_id_hosts"),
        sa.PrimaryKeyConstraint("id", name="pk_call_history"),
        sa.UniqueConstraint("call_id", name="uq_call_history_call_id"),
    )
    op.create_index("ix_call_history_caller_created", "call_history", ["caller_id", "created_at"])
    op.create_index("ix_call_history_host_created", "call_history", ["host_id", "created_at"])
    op.create_index("ix_call_history_created_at", "call_history", ["created_at"])

    # Keep snapshots transactionally aligned with the authoritative call session,
    # including calls completed by workers and webhook handlers.
    op.execute("""
        CREATE FUNCTION fn_sync_call_history() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE history_status text;
        BEGIN
            IF NEW.status NOT IN ('ended', 'failed', 'rejected', 'cancelled') THEN
                RETURN NEW;
            END IF;
            history_status := CASE
                WHEN NEW.status = 'ended' THEN 'completed'
                WHEN NEW.status = 'failed' AND NEW.failure_reason = 'no_answer' THEN 'missed'
                WHEN NEW.status = 'failed' THEN 'failed'
                ELSE NEW.status
            END;
            INSERT INTO call_history (call_id, caller_id, host_id, call_type, call_status,
                started_at, ended_at, duration_seconds, created_at)
            VALUES (NEW.id, NEW.caller_id, NEW.host_id, NEW.call_type, history_status,
                COALESCE(NEW.started_at, NEW.created_at), NEW.ended_at,
                CASE WHEN NEW.connected_at IS NULL THEN 0 ELSE NEW.duration_seconds END,
                NEW.created_at)
            ON CONFLICT (call_id) DO UPDATE SET
                caller_id = EXCLUDED.caller_id, host_id = EXCLUDED.host_id,
                call_type = EXCLUDED.call_type, call_status = EXCLUDED.call_status,
                started_at = EXCLUDED.started_at, ended_at = EXCLUDED.ended_at,
                duration_seconds = EXCLUDED.duration_seconds;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER trg_sync_call_history
        AFTER INSERT OR UPDATE OF status, started_at, ended_at, duration_seconds, connected_at, failure_reason
        ON calls FOR EACH ROW EXECUTE FUNCTION fn_sync_call_history();
    """)

    # Backfill terminal sessions created before this migration.
    op.execute("""
        INSERT INTO call_history (call_id, caller_id, host_id, call_type, call_status,
            started_at, ended_at, duration_seconds, created_at)
        SELECT id, caller_id, host_id, call_type,
            CASE WHEN status = 'ended' THEN 'completed'
                 WHEN status = 'failed' AND failure_reason = 'no_answer' THEN 'missed'
                 WHEN status = 'failed' THEN 'failed' ELSE status END,
            COALESCE(started_at, created_at), ended_at,
            CASE WHEN connected_at IS NULL THEN 0 ELSE duration_seconds END, created_at
        FROM calls WHERE status IN ('ended', 'failed', 'rejected', 'cancelled')
    """)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS trg_sync_call_history ON calls")
    op.execute("DROP FUNCTION IF EXISTS fn_sync_call_history()")
    op.drop_index("ix_call_history_created_at", table_name="call_history")
    op.drop_index("ix_call_history_host_created", table_name="call_history")
    op.drop_index("ix_call_history_caller_created", table_name="call_history")
    op.drop_table("call_history")
