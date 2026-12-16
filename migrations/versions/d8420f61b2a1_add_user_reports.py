"""merge app user management changes with current develop migrations

Revision ID: d8420f61b2a1
Revises: cb113225e33f, 20261212_0002
Create Date: 2026-12-14 00:00:00.000000
"""

from typing import Sequence, Union

revision: str = "d8420f61b2a1"
down_revision: Union[str, Sequence[str], None] = (
    "cb113225e33f",
    "20261212_0002",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
