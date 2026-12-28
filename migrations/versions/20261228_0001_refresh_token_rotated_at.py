"""Remember when a refresh token was exchanged at /auth/refresh.

Adds one nullable column; existing rows are unchanged (NULL: no grace).

Revision ID: 20261228_0001
Revises: 20261226_0002
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision = "20261228_0001"
down_revision: Union[str, Sequence[str], None] = "20261226_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("refresh_tokens", sa.Column("rotated_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("refresh_tokens", "rotated_at")
