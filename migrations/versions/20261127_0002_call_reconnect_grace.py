"""Persist LiveKit room and participant reconnection state."""
from alembic import op
import sqlalchemy as sa

revision = "20261127_0002"
down_revision = "20261127_0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for name in ("livekit_room_sid", "caller_session_sid", "host_session_sid"):
        op.add_column("calls", sa.Column(name, sa.String(255), nullable=True))
    for name in ("livekit_room_created_ms", "caller_session_joined_ms", "host_session_joined_ms"):
        op.add_column("calls", sa.Column(name, sa.BigInteger(), nullable=True))
    for name in ("caller_reconnect_deadline", "host_reconnect_deadline", "livekit_room_finished_at"):
        op.add_column("calls", sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    for name in (
        "livekit_room_finished_at", "host_reconnect_deadline", "caller_reconnect_deadline",
        "host_session_joined_ms", "caller_session_joined_ms", "livekit_room_created_ms",
        "host_session_sid", "caller_session_sid", "livekit_room_sid",
    ):
        op.drop_column("calls", name)
