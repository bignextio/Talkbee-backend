"""add outbox delivery failure counter

Revision ID: ca348f4f9cdf
Revises: 43c4246db0d1
Create Date: 2026-12-15 14:42:45.272648
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "ca348f4f9cdf"

down_revision: Union[str, Sequence[str], None] = (
    "43c4246db0d1"
)

branch_labels: Union[str, Sequence[str], None] = None

depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "outbox_events",
        sa.Column(
            "delivery_failures",
            sa.Integer(),
            server_default=sa.text("0"),
            nullable=False,
        ),
    )

    op.create_check_constraint(
        "ck_outbox_delivery_failures_nonnegative",
        "outbox_events",
        "delivery_failures >= 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_outbox_delivery_failures_nonnegative",
        "outbox_events",
        type_="check",
    )

    op.drop_column(
        "outbox_events",
        "delivery_failures",
    )