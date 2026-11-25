"""add preferred language to users

Revision ID: 22a8c1ad9a59
Revises: 20261124_0003
Create Date: 2026-11-23 17:52:19.633723
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '22a8c1ad9a59'
down_revision: Union[str, Sequence[str], None] = '20261124_0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "preferred_language",
            sa.String(length=10),
            nullable=False,
            server_default="en",
        ),
    )


def downgrade() -> None:
    op.drop_column(
        "users",
        "preferred_language",
    )