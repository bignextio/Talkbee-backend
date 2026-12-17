"""Automated personalized coin package offers.

Tables:

* ``offer_settings``: one row of global limits for the offer engine.
* ``offer_rule_configs``: one row per recommendation rule (thresholds,
  bonus/discount, validity, cooldown, eligible packages).
* ``promotional_offers``: one campaign per (rule, package). The engine keeps
  its price and bonus in step with the rule configuration and package.
* ``user_personalized_offers``: an offer for one user, with an immutable
  snapshot of the package, price and coins at generation time.
* ``personalized_offer_events``: append-only audit trail per user offer.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


JSONType = JSON().with_variant(JSONB(), "postgresql")

OFFER_RULES = (
    "low_balance",
    "almost_exhausted",
    "win_back",
    "high_value",
    "frequent_caller",
    "first_purchase",
)

# Offers a user can still act on.
OPEN_OFFER_STATUSES = ("active", "viewed", "clicked")
OFFER_STATUSES = (*OPEN_OFFER_STATUSES, "converted", "expired", "dismissed", "cancelled")

OFFER_EVENT_TYPES = (
    "generated", "viewed", "clicked", "purchase_initiated", "converted",
    "dismissed", "expired", "cancelled",
)

_rules_sql = ", ".join(f"'{rule}'" for rule in OFFER_RULES)
_statuses_sql = ", ".join(f"'{status}'" for status in OFFER_STATUSES)
_open_sql = ", ".join(f"'{status}'" for status in OPEN_OFFER_STATUSES)
_events_sql = ", ".join(f"'{event}'" for event in OFFER_EVENT_TYPES)


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


def _updated_at() -> Mapped[datetime]:
    return mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )


class OfferSettings(Base):
    """Global offer-engine limits. Exactly one row, ``id = 1``."""

    __tablename__ = "offer_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_offer_settings_singleton"),
        CheckConstraint("max_offers_per_user_per_day >= 0", name="ck_offer_settings_daily_cap"),
        CheckConstraint("max_active_offers_per_user >= 1", name="ck_offer_settings_active_cap"),
        CheckConstraint("max_conversions_per_user_per_30_days >= 0", name="ck_offer_settings_conversion_cap"),
        CheckConstraint("max_bonus_coins > 0", name="ck_offer_settings_max_bonus"),
        CheckConstraint(
            "max_discount_percentage >= 0 AND max_discount_percentage <= 90",
            name="ck_offer_settings_max_discount",
        ),
        CheckConstraint("min_final_price > 0", name="ck_offer_settings_min_price"),
        CheckConstraint("min_calls_for_eligibility >= 0", name="ck_offer_settings_min_calls"),
        CheckConstraint("generation_interval_minutes >= 5", name="ck_offer_settings_interval"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    max_offers_per_user_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=2, server_default=text("2"))
    max_active_offers_per_user: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    max_conversions_per_user_per_30_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=4, server_default=text("4"),
    )
    max_bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=2000, server_default=text("2000"))
    max_discount_percentage: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("30"), server_default=text("30"),
    )
    min_final_price: Mapped[Decimal] = mapped_column(
        Numeric(10, 2), nullable=False, default=Decimal("1.00"), server_default=text("1.00"),
    )
    # Minimum calls (all time) before any rule other than first_purchase applies.
    min_calls_for_eligibility: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default=text("1"))
    generation_interval_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default=text("60"),
    )
    last_generation_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_generation_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class OfferRuleConfig(Base):
    """Configuration of one recommendation rule."""

    __tablename__ = "offer_rule_configs"
    __table_args__ = (
        CheckConstraint(f"rule_key IN ({_rules_sql})", name="ck_offer_rule_configs_rule_key"),
        CheckConstraint(
            "bonus_percentage >= 0 AND bonus_percentage <= 200",
            name="ck_offer_rule_configs_bonus_percentage",
        ),
        CheckConstraint(
            "discount_percentage >= 0 AND discount_percentage <= 90",
            name="ck_offer_rule_configs_discount_percentage",
        ),
        CheckConstraint("bonus_percentage > 0 OR discount_percentage > 0", name="ck_offer_rule_configs_has_benefit"),
        CheckConstraint("max_bonus_coins IS NULL OR max_bonus_coins > 0", name="ck_offer_rule_configs_max_bonus"),
        CheckConstraint(
            "validity_minutes >= 5 AND validity_minutes <= 43200",
            name="ck_offer_rule_configs_validity",
        ),
        CheckConstraint("cooldown_hours >= 0", name="ck_offer_rule_configs_cooldown"),
    )

    rule_key: Mapped[str] = mapped_column(String(40), primary_key=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    # Lower runs first; the first matching rule wins for a user in one run.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100, server_default=text("100"))
    bonus_percentage: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False, default=Decimal("0"))
    discount_percentage: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0"), server_default=text("0"),
    )
    max_bonus_coins: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    validity_minutes: Mapped[int] = mapped_column(Integer, nullable=False, default=1440)
    cooldown_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=72)
    # Package ids the rule may recommend; null means every active package.
    eligible_package_ids: Mapped[list[str] | None] = mapped_column(JSONType, nullable=True)
    # Rule-specific thresholds; see personalized_offer_service.DEFAULT_RULES.
    thresholds: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    # Optional admin overrides. Null uses the localized default text.
    title_template: Mapped[str | None] = mapped_column(String(150), nullable=True)
    description_template: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class PromotionalOffer(Base):
    """A campaign: what a rule offers for one package."""

    __tablename__ = "promotional_offers"
    __table_args__ = (
        UniqueConstraint("target_rule", "package_id", name="uq_promotional_offers_rule_package"),
        CheckConstraint(f"target_rule IN ({_rules_sql})", name="ck_promotional_offers_target_rule"),
        CheckConstraint("original_price > 0", name="ck_promotional_offers_original_price"),
        CheckConstraint(
            "discounted_price IS NULL OR (discounted_price > 0 AND discounted_price < original_price)",
            name="ck_promotional_offers_discounted_price",
        ),
        CheckConstraint("bonus_coins >= 0", name="ck_promotional_offers_bonus_coins"),
        CheckConstraint(
            "discount_percentage >= 0 AND discount_percentage <= 90",
            name="ck_promotional_offers_discount_percentage",
        ),
        CheckConstraint(
            "bonus_coins > 0 OR discounted_price IS NOT NULL",
            name="ck_promotional_offers_has_benefit",
        ),
        Index("ix_promotional_offers_package_id", "package_id"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    title: Mapped[str] = mapped_column(String(150), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    offer_type: Mapped[str] = mapped_column(String(30), nullable=False)
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("coin_packages.id", name="fk_promotional_offers_package_id"),
        nullable=False,
    )
    original_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    discounted_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    discount_percentage: Mapped[Decimal] = mapped_column(
        Numeric(5, 2), nullable=False, default=Decimal("0"), server_default=text("0"),
    )
    target_rule: Mapped[str] = mapped_column(String(40), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()


class UserPersonalizedOffer(Base):
    """One user's offer, with prices and coins frozen when it was generated."""

    __tablename__ = "user_personalized_offers"
    __table_args__ = (
        CheckConstraint(f"status IN ({_statuses_sql})", name="ck_user_personalized_offers_status"),
        CheckConstraint(f"target_rule IN ({_rules_sql})", name="ck_user_personalized_offers_target_rule"),
        CheckConstraint("original_price > 0", name="ck_user_personalized_offers_original_price"),
        CheckConstraint(
            "discounted_price IS NULL OR (discounted_price > 0 AND discounted_price < original_price)",
            name="ck_user_personalized_offers_discounted_price",
        ),
        CheckConstraint("coin_amount > 0", name="ck_user_personalized_offers_coin_amount"),
        CheckConstraint("package_bonus_coins >= 0", name="ck_user_personalized_offers_package_bonus"),
        CheckConstraint("bonus_coins >= 0", name="ck_user_personalized_offers_bonus_coins"),
        CheckConstraint(
            "total_coins = coin_amount + package_bonus_coins + bonus_coins",
            name="ck_user_personalized_offers_total_coins",
        ),
        CheckConstraint("expires_at > generated_at", name="ck_user_personalized_offers_expiry"),
        CheckConstraint(
            "(status = 'converted') = (converted_at IS NOT NULL AND purchase_id IS NOT NULL)",
            name="ck_user_personalized_offers_conversion",
        ),
        # One open offer per user and campaign.
        Index(
            "uq_user_personalized_offers_open_campaign",
            "user_id", "promotional_offer_id",
            unique=True,
            postgresql_where=text(f"status IN ({_open_sql})"),
            sqlite_where=text(f"status IN ({_open_sql})"),
        ),
        Index("ix_user_personalized_offers_user_status_expiry", "user_id", "status", "expires_at"),
        Index("ix_user_personalized_offers_user_rule_generated", "user_id", "target_rule", "generated_at"),
        Index(
            "ix_user_personalized_offers_open_expiry",
            "expires_at",
            postgresql_where=text(f"status IN ({_open_sql})"),
            sqlite_where=text(f"status IN ({_open_sql})"),
        ),
        Index("ix_user_personalized_offers_generated_at", "generated_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", name="fk_user_personalized_offers_user_id"), nullable=False,
    )
    promotional_offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("promotional_offers.id", name="fk_user_personalized_offers_promotional_offer_id"),
        nullable=False,
    )
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("coin_packages.id", name="fk_user_personalized_offers_package_id"),
        nullable=False,
    )
    target_rule: Mapped[str] = mapped_column(String(40), nullable=False)
    offer_title: Mapped[str] = mapped_column(String(150), nullable=False)
    offer_description: Mapped[str] = mapped_column(String(500), nullable=False)
    # Snapshot of the package and the benefit at generation time.
    package_name: Mapped[str] = mapped_column(String(100), nullable=False)
    coin_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    package_bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    original_price: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    discounted_price: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active", server_default=text("'active'"))
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    viewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    clicked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    converted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purchase_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("coin_purchases.id", name="fk_user_personalized_offers_purchase_id"),
        nullable=True,
    )
    # Pending purchase started from this offer; reused so one offer maps to one
    # Razorpay order at a time.
    pending_purchase_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("coin_purchases.id", name="fk_user_personalized_offers_pending_purchase_id"),
        nullable=True,
    )
    # Why the offer was generated: rule inputs, localization keys and params.
    offer_metadata: Mapped[dict] = mapped_column("metadata", JSONType, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = _updated_at()

    @property
    def final_price(self) -> Decimal:
        return self.discounted_price if self.discounted_price is not None else self.original_price

    @property
    def is_open(self) -> bool:
        return self.status in OPEN_OFFER_STATUSES


class PersonalizedOfferEvent(Base):
    """Append-only audit record of what happened to a user offer."""

    __tablename__ = "personalized_offer_events"
    __table_args__ = (
        CheckConstraint(f"event_type IN ({_events_sql})", name="ck_personalized_offer_events_type"),
        Index("ix_personalized_offer_events_offer_created", "user_offer_id", "created_at"),
        Index("ix_personalized_offer_events_type_created", "event_type", "created_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_offer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "user_personalized_offers.id",
            name="fk_personalized_offer_events_user_offer_id",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", name="fk_personalized_offer_events_user_id"), nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # "user", "system" or "admin:<uuid>".
    actor: Mapped[str] = mapped_column(String(60), nullable=False, default="system")
    details: Mapped[dict] = mapped_column(JSONType, nullable=False, default=dict)
    created_at: Mapped[datetime] = _created_at()
