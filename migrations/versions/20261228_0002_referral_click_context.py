"""Source, device and approximate location of link clicks.

Adds six nullable columns to referral_events; existing rows are unchanged.

Revision ID: 20261228_0002
Revises: 20261228_0001
Create Date: 2026-12-28
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision = "20261228_0002"
down_revision: Union[str, Sequence[str], None] = "20261228_0001"
branch_labels = None
depends_on = None

COLUMNS = (("click_source", 20), ("referrer_host", 100), ("device", 10), ("country", 2), ("region", 80), ("city", 80))


def upgrade() -> None:
    for name, length in COLUMNS:
        op.add_column("referral_events", sa.Column(name, sa.String(length), nullable=True))


def downgrade() -> None:
    for name, _ in reversed(COLUMNS):
        op.drop_column("referral_events", name)
