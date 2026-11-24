"""Call incoming management support."""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261124_0001"
down_revision: Union[str, Sequence[str], None] = "20261118_0001"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.add_column("hosts", sa.Column("audio_coins_per_minute", sa.Integer(), nullable=True))
    op.add_column("hosts", sa.Column("video_coins_per_minute", sa.Integer(), nullable=True))
    op.create_check_constraint("ck_hosts_audio_rate_positive", "hosts", "audio_coins_per_minute IS NULL OR audio_coins_per_minute > 0")
    op.create_check_constraint("ck_hosts_video_rate_positive", "hosts", "video_coins_per_minute IS NULL OR video_coins_per_minute > 0")
    op.add_column("calls", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("calls", sa.Column("failure_reason", sa.String(100), nullable=True))
    op.add_column("calls", sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table("wallets",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("coin_balance", sa.Integer(), server_default="0", nullable=False),
        sa.CheckConstraint("coin_balance >= 0", name="ck_wallets_coin_balance_nonnegative"))
    op.create_table("outbox_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("aggregate_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("published_at", sa.DateTime(timezone=True)), sa.Column("last_error", sa.Text()))
    op.create_index("ix_outbox_pending", "outbox_events", ["available_at"], postgresql_where=sa.text("published_at IS NULL"))
    op.create_index("uq_calls_active_caller", "calls", ["caller_id"], unique=True, postgresql_where=sa.text("status IN ('initiated','ringing','accepted')"))
    op.create_index("uq_calls_active_host", "calls", ["host_id"], unique=True, postgresql_where=sa.text("status IN ('initiated','ringing','accepted')"))

def downgrade() -> None:
    op.drop_index("uq_calls_active_host", table_name="calls")
    op.drop_index("uq_calls_active_caller", table_name="calls")
    op.drop_index("ix_outbox_pending", table_name="outbox_events")
    op.drop_table("outbox_events")
    op.drop_table("wallets")
    op.drop_column("calls", "rejected_at")
    op.drop_column("calls", "failure_reason")
    op.drop_column("calls", "expires_at")
    op.drop_column("hosts", "video_coins_per_minute")
    op.drop_constraint("ck_hosts_audio_rate_positive", "hosts", type_="check")
    op.drop_constraint("ck_hosts_video_rate_positive", "hosts", type_="check")
    op.drop_column("hosts", "audio_coins_per_minute")
