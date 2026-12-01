"""create host ratings

Revision ID: 737d233ea721
Revises: 20261201_0001
Create Date: 2026-12-01 13:57:40.020974
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = '737d233ea721'
down_revision: Union[str, Sequence[str], None] = '20261201_0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
