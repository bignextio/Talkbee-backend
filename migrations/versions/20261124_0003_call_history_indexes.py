"""Add compound indexes for paginated caller/host call history."""
from typing import Sequence, Union

from alembic import op

revision: str = "20261124_0003"
down_revision: Union[str, Sequence[str], None] = "20261124_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index("ix_calls_caller_created", "calls", ["caller_id", "created_at"])
    op.create_index("ix_calls_host_created", "calls", ["host_id", "created_at"])
    op.create_index("ix_calls_status_created", "calls", ["status", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_calls_status_created", table_name="calls")
    op.drop_index("ix_calls_host_created", table_name="calls")
    op.drop_index("ix_calls_caller_created", table_name="calls")
