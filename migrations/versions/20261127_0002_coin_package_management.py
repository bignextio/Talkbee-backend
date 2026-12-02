"""Create coin packages and purchases and seed the package catalog."""

from decimal import Decimal

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "20261127_0003"
down_revision = "20261127_0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    packages = op.create_table(
        "coin_packages",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("coin_amount", sa.BigInteger(), nullable=False),
        sa.Column("price", sa.Numeric(10, 2), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False, server_default="INR"),
        sa.Column("bonus_coins", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("is_popular", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("display_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("coin_amount > 0", name="ck_coin_packages_coin_amount_positive"),
        sa.CheckConstraint("bonus_coins >= 0", name="ck_coin_packages_bonus_coins_nonnegative"),
        sa.CheckConstraint("price > 0", name="ck_coin_packages_price_positive"),
    )

    op.create_table(
        "coin_purchases",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
        ),
        sa.Column(
            "user_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_coin_purchases_user_id_users"),
            nullable=False,
        ),
        sa.Column(
            "package_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "coin_packages.id",
                name="fk_coin_purchases_package_id_coin_packages",
            ),
            nullable=False,
        ),
        sa.Column("purchase_reference", sa.String(100), nullable=False),
        sa.Column("coin_amount", sa.BigInteger(), nullable=False),
        sa.Column("bonus_coins", sa.BigInteger(), nullable=False),
        sa.Column("total_coins", sa.BigInteger(), nullable=False),
        sa.Column("amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("payment_status", sa.String(30), nullable=False, server_default="pending"),
        sa.Column("payment_provider", sa.String(30), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("purchase_reference", name="uq_coin_purchases_purchase_reference"),
        sa.CheckConstraint(
            "payment_status IN ('pending', 'paid', 'failed', 'refunded')",
            name="ck_coin_purchases_payment_status",
        ),
        sa.CheckConstraint(
            "total_coins = coin_amount + bonus_coins",
            name="ck_coin_purchases_total_coins",
        ),
    )

    seed_packages = [
        ("Starter", 100, 0, Decimal("49.00"), False),
        ("Basic", 250, 25, Decimal("99.00"), False),
        ("Standard", 600, 100, Decimal("199.00"), True),
        ("Premium", 1500, 300, Decimal("399.00"), False),
        ("Pro", 3500, 750, Decimal("799.00"), False),
        ("Ultimate", 8000, 2000, Decimal("1499.00"), False),
    ]
    op.bulk_insert(
        packages,
        [
            {
                "name": name,
                "description": f"{name} coin package",
                "coin_amount": coin_amount,
                "bonus_coins": bonus_coins,
                "price": price,
                "is_popular": is_popular,
                "display_order": display_order,
            }
            for display_order, (name, coin_amount, bonus_coins, price, is_popular)
            in enumerate(seed_packages, start=1)
        ],
    )


def downgrade() -> None:
    op.drop_table("coin_purchases")
    op.drop_table("coin_packages")
