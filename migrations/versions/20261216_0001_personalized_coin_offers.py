"""personalized coin package offers

Revision ID: 20261216_0001
Revises: 20261212_0002
Create Date: 2026-12-16
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "20261216_0001"
down_revision: Union[str, Sequence[str], None] = "20261212_0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


RULES = ("low_balance", "almost_exhausted", "win_back", "high_value", "frequent_caller", "first_purchase")
OPEN = ("active", "viewed", "clicked")
STATUSES = (*OPEN, "converted", "expired", "dismissed", "cancelled")
EVENTS = ("generated", "viewed", "clicked", "purchase_initiated", "converted", "dismissed", "expired", "cancelled")


def _in(values) -> str:
    return ", ".join(f"'{value}'" for value in values)


# Frozen copy of personalized_offer_service.DEFAULT_RULES at this revision.
SEED_RULES = [
    {"rule_key": "low_balance", "priority": 10, "bonus_percentage": 20, "validity_minutes": 60,
     "cooldown_hours": 24, "max_bonus_coins": 1000,
     "thresholds": {"min_purchases": 1, "balance_days_of_usage": 1.0, "cover_days": 7}},
    {"rule_key": "almost_exhausted", "priority": 20, "bonus_percentage": 15, "validity_minutes": 360,
     "cooldown_hours": 48, "max_bonus_coins": 1000,
     "thresholds": {"min_purchases": 1, "min_consumed_ratio": 0.7, "max_consumed_ratio": 0.9}},
    {"rule_key": "frequent_caller", "priority": 30, "bonus_percentage": 20, "validity_minutes": 1440,
     "cooldown_hours": 72, "max_bonus_coins": 1500,
     "thresholds": {"min_calls_7_days": 5, "min_daily_coins": 50, "video_share_for_video_offer": 0.6}},
    {"rule_key": "high_value", "priority": 40, "bonus_percentage": 25, "validity_minutes": 1440,
     "cooldown_hours": 168, "max_bonus_coins": 2000,
     "thresholds": {"min_purchases": 3, "spend_multiplier": 1.5, "window_days": 90}},
    {"rule_key": "win_back", "priority": 50, "bonus_percentage": 15, "validity_minutes": 4320,
     "cooldown_hours": 168, "max_bonus_coins": 1000,
     "thresholds": {"min_purchases": 1, "min_inactive_days": 3, "max_inactive_days": 7}},
    {"rule_key": "first_purchase", "priority": 60, "bonus_percentage": 20, "validity_minutes": 1440,
     "cooldown_hours": 168, "max_bonus_coins": 500,
     "thresholds": {"min_calls": 1}},
]

json_type = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _timestamps():
    return [
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ]


def upgrade() -> None:
    settings = op.create_table(
        "offer_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("max_offers_per_user_per_day", sa.Integer(), nullable=False, server_default=sa.text("2")),
        sa.Column("max_active_offers_per_user", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("max_conversions_per_user_per_30_days", sa.Integer(), nullable=False, server_default=sa.text("4")),
        sa.Column("max_bonus_coins", sa.BigInteger(), nullable=False, server_default=sa.text("2000")),
        sa.Column("max_discount_percentage", sa.Numeric(5, 2), nullable=False, server_default=sa.text("30")),
        sa.Column("min_final_price", sa.Numeric(10, 2), nullable=False, server_default=sa.text("1.00")),
        sa.Column("min_calls_for_eligibility", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("generation_interval_minutes", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("last_generation_started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_generation_completed_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.CheckConstraint("id = 1", name="ck_offer_settings_singleton"),
        sa.CheckConstraint("max_offers_per_user_per_day >= 0", name="ck_offer_settings_daily_cap"),
        sa.CheckConstraint("max_active_offers_per_user >= 1", name="ck_offer_settings_active_cap"),
        sa.CheckConstraint("max_conversions_per_user_per_30_days >= 0", name="ck_offer_settings_conversion_cap"),
        sa.CheckConstraint("max_bonus_coins > 0", name="ck_offer_settings_max_bonus"),
        sa.CheckConstraint(
            "max_discount_percentage >= 0 AND max_discount_percentage <= 90", name="ck_offer_settings_max_discount",
        ),
        sa.CheckConstraint("min_final_price > 0", name="ck_offer_settings_min_price"),
        sa.CheckConstraint("min_calls_for_eligibility >= 0", name="ck_offer_settings_min_calls"),
        sa.CheckConstraint("generation_interval_minutes >= 5", name="ck_offer_settings_interval"),
    )
    op.bulk_insert(settings, [{"id": 1}])

    rules = op.create_table(
        "offer_rule_configs",
        sa.Column("rule_key", sa.String(40), primary_key=True),
        sa.Column("is_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("priority", sa.Integer(), nullable=False, server_default=sa.text("100")),
        sa.Column("bonus_percentage", sa.Numeric(5, 2), nullable=False),
        sa.Column("discount_percentage", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("max_bonus_coins", sa.BigInteger(), nullable=True),
        sa.Column("validity_minutes", sa.Integer(), nullable=False),
        sa.Column("cooldown_hours", sa.Integer(), nullable=False),
        sa.Column("eligible_package_ids", json_type, nullable=True),
        sa.Column("thresholds", json_type, nullable=False),
        sa.Column("title_template", sa.String(150), nullable=True),
        sa.Column("description_template", sa.String(500), nullable=True),
        *_timestamps(),
        sa.CheckConstraint(f"rule_key IN ({_in(RULES)})", name="ck_offer_rule_configs_rule_key"),
        sa.CheckConstraint(
            "bonus_percentage >= 0 AND bonus_percentage <= 200", name="ck_offer_rule_configs_bonus_percentage",
        ),
        sa.CheckConstraint(
            "discount_percentage >= 0 AND discount_percentage <= 90", name="ck_offer_rule_configs_discount_percentage",
        ),
        sa.CheckConstraint("bonus_percentage > 0 OR discount_percentage > 0", name="ck_offer_rule_configs_has_benefit"),
        sa.CheckConstraint("max_bonus_coins IS NULL OR max_bonus_coins > 0", name="ck_offer_rule_configs_max_bonus"),
        sa.CheckConstraint(
            "validity_minutes >= 5 AND validity_minutes <= 43200", name="ck_offer_rule_configs_validity",
        ),
        sa.CheckConstraint("cooldown_hours >= 0", name="ck_offer_rule_configs_cooldown"),
    )
    op.bulk_insert(rules, SEED_RULES)

    op.create_table(
        "promotional_offers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("title", sa.String(150), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("offer_type", sa.String(30), nullable=False),
        sa.Column(
            "package_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coin_packages.id", name="fk_promotional_offers_package_id"), nullable=False,
        ),
        sa.Column("original_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("discounted_price", sa.Numeric(10, 2), nullable=True),
        sa.Column("bonus_coins", sa.BigInteger(), nullable=False),
        sa.Column("discount_percentage", sa.Numeric(5, 2), nullable=False, server_default=sa.text("0")),
        sa.Column("target_rule", sa.String(40), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        *_timestamps(),
        sa.UniqueConstraint("target_rule", "package_id", name="uq_promotional_offers_rule_package"),
        sa.CheckConstraint(f"target_rule IN ({_in(RULES)})", name="ck_promotional_offers_target_rule"),
        sa.CheckConstraint("original_price > 0", name="ck_promotional_offers_original_price"),
        sa.CheckConstraint(
            "discounted_price IS NULL OR (discounted_price > 0 AND discounted_price < original_price)",
            name="ck_promotional_offers_discounted_price",
        ),
        sa.CheckConstraint("bonus_coins >= 0", name="ck_promotional_offers_bonus_coins"),
        sa.CheckConstraint(
            "discount_percentage >= 0 AND discount_percentage <= 90", name="ck_promotional_offers_discount_percentage",
        ),
        sa.CheckConstraint(
            "bonus_coins > 0 OR discounted_price IS NOT NULL", name="ck_promotional_offers_has_benefit",
        ),
    )
    op.create_index("ix_promotional_offers_package_id", "promotional_offers", ["package_id"])

    op.create_table(
        "user_personalized_offers",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_user_personalized_offers_user_id"), nullable=False,
        ),
        sa.Column(
            "promotional_offer_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("promotional_offers.id", name="fk_user_personalized_offers_promotional_offer_id"),
            nullable=False,
        ),
        sa.Column(
            "package_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coin_packages.id", name="fk_user_personalized_offers_package_id"), nullable=False,
        ),
        sa.Column("target_rule", sa.String(40), nullable=False),
        sa.Column("offer_title", sa.String(150), nullable=False),
        sa.Column("offer_description", sa.String(500), nullable=False),
        sa.Column("package_name", sa.String(100), nullable=False),
        sa.Column("coin_amount", sa.BigInteger(), nullable=False),
        sa.Column("package_bonus_coins", sa.BigInteger(), nullable=False),
        sa.Column("bonus_coins", sa.BigInteger(), nullable=False),
        sa.Column("total_coins", sa.BigInteger(), nullable=False),
        sa.Column("original_price", sa.Numeric(10, 2), nullable=False),
        sa.Column("discounted_price", sa.Numeric(10, 2), nullable=True),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'active'")),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("viewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("clicked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("converted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "purchase_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coin_purchases.id", name="fk_user_personalized_offers_purchase_id"), nullable=True,
        ),
        sa.Column(
            "pending_purchase_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("coin_purchases.id", name="fk_user_personalized_offers_pending_purchase_id"),
            nullable=True,
        ),
        sa.Column("metadata", json_type, nullable=False),
        *_timestamps(),
        sa.CheckConstraint(f"status IN ({_in(STATUSES)})", name="ck_user_personalized_offers_status"),
        sa.CheckConstraint(f"target_rule IN ({_in(RULES)})", name="ck_user_personalized_offers_target_rule"),
        sa.CheckConstraint("original_price > 0", name="ck_user_personalized_offers_original_price"),
        sa.CheckConstraint(
            "discounted_price IS NULL OR (discounted_price > 0 AND discounted_price < original_price)",
            name="ck_user_personalized_offers_discounted_price",
        ),
        sa.CheckConstraint("coin_amount > 0", name="ck_user_personalized_offers_coin_amount"),
        sa.CheckConstraint("package_bonus_coins >= 0", name="ck_user_personalized_offers_package_bonus"),
        sa.CheckConstraint("bonus_coins >= 0", name="ck_user_personalized_offers_bonus_coins"),
        sa.CheckConstraint(
            "total_coins = coin_amount + package_bonus_coins + bonus_coins",
            name="ck_user_personalized_offers_total_coins",
        ),
        sa.CheckConstraint("expires_at > generated_at", name="ck_user_personalized_offers_expiry"),
        sa.CheckConstraint(
            "(status = 'converted') = (converted_at IS NOT NULL AND purchase_id IS NOT NULL)",
            name="ck_user_personalized_offers_conversion",
        ),
    )
    op.create_index(
        "uq_user_personalized_offers_open_campaign", "user_personalized_offers",
        ["user_id", "promotional_offer_id"], unique=True,
        postgresql_where=sa.text(f"status IN ({_in(OPEN)})"),
    )
    op.create_index(
        "ix_user_personalized_offers_user_status_expiry", "user_personalized_offers",
        ["user_id", "status", "expires_at"],
    )
    op.create_index(
        "ix_user_personalized_offers_user_rule_generated", "user_personalized_offers",
        ["user_id", "target_rule", "generated_at"],
    )
    op.create_index(
        "ix_user_personalized_offers_open_expiry", "user_personalized_offers", ["expires_at"],
        postgresql_where=sa.text(f"status IN ({_in(OPEN)})"),
    )
    op.create_index("ix_user_personalized_offers_generated_at", "user_personalized_offers", ["generated_at"])

    op.create_table(
        "personalized_offer_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column(
            "user_offer_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "user_personalized_offers.id", name="fk_personalized_offer_events_user_offer_id", ondelete="CASCADE",
            ),
            nullable=False,
        ),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", name="fk_personalized_offer_events_user_id"), nullable=False,
        ),
        sa.Column("event_type", sa.String(30), nullable=False),
        sa.Column("actor", sa.String(60), nullable=False),
        sa.Column("details", json_type, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(f"event_type IN ({_in(EVENTS)})", name="ck_personalized_offer_events_type"),
    )
    op.create_index(
        "ix_personalized_offer_events_offer_created", "personalized_offer_events", ["user_offer_id", "created_at"],
    )
    op.create_index(
        "ix_personalized_offer_events_type_created", "personalized_offer_events", ["event_type", "created_at"],
    )

    # coin_purchases: offer snapshot columns. Existing rows keep offer_bonus_coins = 0.
    op.add_column(
        "coin_purchases",
        sa.Column("offer_bonus_coins", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("coin_purchases", sa.Column("original_amount", sa.Numeric(10, 2), nullable=True))
    op.add_column("coin_purchases", sa.Column("personalized_offer_id", postgresql.UUID(as_uuid=True), nullable=True))
    op.create_foreign_key(
        "fk_coin_purchases_personalized_offer_id", "coin_purchases", "user_personalized_offers",
        ["personalized_offer_id"], ["id"],
    )
    op.drop_constraint("ck_coin_purchases_total_coins", "coin_purchases", type_="check")
    op.create_check_constraint(
        "ck_coin_purchases_total_coins", "coin_purchases",
        "total_coins = coin_amount + bonus_coins + offer_bonus_coins",
    )
    op.create_check_constraint(
        "ck_coin_purchases_offer_bonus_nonnegative", "coin_purchases", "offer_bonus_coins >= 0",
    )
    op.create_check_constraint("ck_coin_purchases_amount_positive", "coin_purchases", "amount > 0")
    op.create_check_constraint(
        "ck_coin_purchases_offer_snapshot", "coin_purchases",
        "(personalized_offer_id IS NULL AND offer_bonus_coins = 0 AND original_amount IS NULL)"
        " OR (personalized_offer_id IS NOT NULL AND original_amount IS NOT NULL AND amount <= original_amount)",
    )
    op.create_index(
        "uq_coin_purchases_paid_offer", "coin_purchases", ["personalized_offer_id"], unique=True,
        postgresql_where=sa.text("payment_status = 'paid' AND personalized_offer_id IS NOT NULL"),
    )
    op.create_index(
        "ix_coin_purchases_user_status_paid", "coin_purchases", ["user_id", "payment_status", "paid_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_coin_purchases_user_status_paid", table_name="coin_purchases")
    op.drop_index("uq_coin_purchases_paid_offer", table_name="coin_purchases")
    op.drop_constraint("ck_coin_purchases_offer_snapshot", "coin_purchases", type_="check")
    op.drop_constraint("ck_coin_purchases_amount_positive", "coin_purchases", type_="check")
    op.drop_constraint("ck_coin_purchases_offer_bonus_nonnegative", "coin_purchases", type_="check")
    op.drop_constraint("ck_coin_purchases_total_coins", "coin_purchases", type_="check")
    # Fold any offer bonus into bonus_coins so the original constraint holds.
    op.execute("UPDATE coin_purchases SET bonus_coins = bonus_coins + offer_bonus_coins WHERE offer_bonus_coins > 0")
    op.create_check_constraint(
        "ck_coin_purchases_total_coins", "coin_purchases", "total_coins = coin_amount + bonus_coins",
    )
    op.drop_constraint("fk_coin_purchases_personalized_offer_id", "coin_purchases", type_="foreignkey")
    op.drop_column("coin_purchases", "personalized_offer_id")
    op.drop_column("coin_purchases", "original_amount")
    op.drop_column("coin_purchases", "offer_bonus_coins")

    op.drop_table("personalized_offer_events")
    op.drop_table("user_personalized_offers")
    op.drop_table("promotional_offers")
    op.drop_table("offer_rule_configs")
    op.drop_table("offer_settings")
