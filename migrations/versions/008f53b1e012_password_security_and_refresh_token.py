"""password security and refresh token

Revision ID: 008f53b1e012
Revises: ea216c7e09fd, ff5cb7e82163
Create Date: 2026-11-13 15:01:14.408876
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '008f53b1e012'
down_revision: Union[str, Sequence[str], None] = ('ea216c7e09fd', 'ff5cb7e82163')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
