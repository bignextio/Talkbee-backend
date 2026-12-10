"""track Razorpay order and payment ids on coin purchases

Revision ID: 20261210_0001
Revises: 928cdba083bd
Create Date: 2026-12-10 13:30:00
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261210_0001"
down_revision: Union[str, Sequence[str], None] = "928cdba083bd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("coin_purchases", sa.Column("provider_order_id", sa.String(64), nullable=True))
    op.add_column("coin_purchases", sa.Column("provider_payment_id", sa.String(64), nullable=True))
    op.add_column("coin_purchases", sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True))
    op.create_unique_constraint(
        "uq_coin_purchases_provider_order_id", "coin_purchases", ["provider_order_id"]
    )
    op.create_unique_constraint(
        "uq_coin_purchases_provider_payment_id", "coin_purchases", ["provider_payment_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_coin_purchases_provider_payment_id", "coin_purchases", type_="unique")
    op.drop_constraint("uq_coin_purchases_provider_order_id", "coin_purchases", type_="unique")
    op.drop_column("coin_purchases", "paid_at")
    op.drop_column("coin_purchases", "provider_payment_id")
    op.drop_column("coin_purchases", "provider_order_id")
