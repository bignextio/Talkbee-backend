"""merge admin user management and account deletion heads

Revision ID: 61606e2aa79a
Revises: d8420f61b2a1, 20261218_0001
Create Date: 2026-12-16 17:05:34.278132
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '61606e2aa79a'
down_revision: Union[str, Sequence[str], None] = ('d8420f61b2a1', '20261218_0001')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
