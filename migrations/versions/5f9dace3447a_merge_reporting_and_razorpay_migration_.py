"""merge reporting and razorpay migration heads

Revision ID: 5f9dace3447a
Revises: 093a7d8d350a, 20261210_0001
Create Date: 2026-12-10 13:23:46.125384
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '5f9dace3447a'
down_revision: Union[str, Sequence[str], None] = ('093a7d8d350a', '20261210_0001')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
