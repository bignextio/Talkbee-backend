"""add app user management fields

Revision ID: cb113225e33f
Revises: 928cdba083bd
Create Date: 2026-12-08 17:12:40.473008
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'cb113225e33f'
down_revision: Union[str, Sequence[str], None] = '928cdba083bd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

def upgrade() -> None:
    # Account deletion and user management are independent migration branches.
    # Both introduce deleted_at, and deployed databases may already contain
    # these fields. Preserve existing definitions and values on either path.
    op.add_column(
        "users", sa.Column("phone", sa.String(32), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "users",
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "users",
        sa.Column("blocked_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "users",
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        if_not_exists=True,
    )
    op.add_column(
        "users",
        sa.Column(
            "token_version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_column("users", "token_version")
    # Shared with account deletion; retain this column and its historical data.
    op.drop_column("users", "blocked_at")
    op.drop_column("users", "last_login_at")
    op.drop_column("users", "phone")
