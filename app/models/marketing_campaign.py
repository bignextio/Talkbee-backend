"""Marketing referral campaigns: codes, batches, expenses and attribution.

A campaign is an independent referral program with its own public code,
rewards, qualification and limits. Referrals it creates live in the shared
``referrals`` table (``referrals.campaign_id``) and are credited through the
same wallet ledger as organic referrals. The rules that applied when a
referral was accepted are copied to ``referrals.rules_snapshot``, so editing a
campaign never changes what an existing referral earns.
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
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
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

CAMPAIGN_TYPES = ("qr_marketing", "influencer", "social_media", "college", "affiliate", "offline", "other")
CAMPAIGN_STATUSES = ("draft", "active", "paused", "completed", "archived")
RECIPIENT_MODES = ("designated_account", "beneficiary_account", "none")
QUALIFICATION_EVENTS = ("registration", "first_purchase", "paid_call", "paid_call_purchased_coins")
REWARD_TYPES = ("fixed_coins",)
ATTRIBUTION_SOURCES = ("install_referrer", "link", "manual", "signup", "legacy_utm")
ATTRIBUTION_OUTCOMES = ("referred", "tracked", "not_eligible", "limit_reached", "campaign_inactive")

# Public codes: letters, digits, "-" and "_", 3-40 characters. A user's own
# code is always exactly ten hex characters, so a campaign code may not have
# that shape: the two can never collide, without any cross-table lookup.
CODE_PATTERN = "^[A-Z0-9][A-Z0-9_-]{2,39}$"
USER_CODE_PATTERN = "^[0-9A-F]{10}$"
SLUG_PATTERN = "^[a-z0-9][a-z0-9_-]{1,59}$"
UTM_PATTERN = "^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ",".join(f"'{value}'" for value in values) + ")"


class MarketingCampaign(Base):
    __tablename__ = "marketing_campaigns"
    __table_args__ = (
        UniqueConstraint("slug", name="uq_marketing_campaigns_slug"),
        CheckConstraint(_in("campaign_type", CAMPAIGN_TYPES), name="ck_marketing_campaigns_type"),
        CheckConstraint(_in("status", CAMPAIGN_STATUSES), name="ck_marketing_campaigns_status"),
        CheckConstraint(_in("reward_recipient_mode", RECIPIENT_MODES), name="ck_marketing_campaigns_recipient_mode"),
        CheckConstraint(_in("reward_type", REWARD_TYPES), name="ck_marketing_campaigns_reward_type"),
        CheckConstraint(_in("qualification_event", QUALIFICATION_EVENTS), name="ck_marketing_campaigns_qualification"),
        CheckConstraint(f"slug ~ '{SLUG_PATTERN}'", name="ck_marketing_campaigns_slug_format"),
        CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_marketing_campaigns_dates"),
        CheckConstraint(
            "referrer_reward_coins >= 0 AND friend_reward_coins >= 0"
            " AND (NOT referrer_reward_enabled OR referrer_reward_coins > 0)"
            " AND (NOT friend_reward_enabled OR friend_reward_coins > 0)",
            name="ck_marketing_campaigns_rewards",
        ),
        # Nobody is paid as referrer without a named recipient.
        CheckConstraint(
            "reward_recipient_mode <> 'none' OR NOT referrer_reward_enabled",
            name="ck_marketing_campaigns_no_recipient_no_reward",
        ),
        CheckConstraint(
            "min_call_seconds >= 0 AND qualification_window_days > 0 AND claim_window_hours > 0"
            " AND minimum_beneficiary_account_age_days >= 0"
            " AND (min_purchase_coins IS NULL OR min_purchase_coins > 0)"
            " AND (min_purchased_coins_spent IS NULL OR min_purchased_coins_spent > 0)",
            name="ck_marketing_campaigns_qualification_values",
        ),
        CheckConstraint(
            "(max_lifetime_referrals IS NULL OR max_lifetime_referrals > 0)"
            " AND (max_daily_referrals IS NULL OR max_daily_referrals > 0)"
            " AND (max_network_signups_per_day IS NULL OR max_network_signups_per_day > 0)"
            " AND (manual_review_threshold_per_day IS NULL OR manual_review_threshold_per_day > 0)",
            name="ck_marketing_campaigns_limits",
        ),
        Index("ix_marketing_campaigns_status_created", "status", "created_at"),
    )

    # Permanent internal ID; the public code can change, this never does.
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500))
    slug: Mapped[str] = mapped_column(String(60), nullable=False)
    campaign_type: Mapped[str] = mapped_column(String(30), nullable=False, default="other", server_default=text("'other'"))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="draft", server_default=text("'draft'"))
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    timezone: Mapped[str] = mapped_column(String(64), nullable=False, default="Asia/Kolkata", server_default=text("'Asia/Kolkata'"))
    internal_notes: Mapped[str | None] = mapped_column(Text)

    # Default UTM tags for generated links; batches add utm_content.
    utm_source: Mapped[str | None] = mapped_column(String(100))
    utm_medium: Mapped[str | None] = mapped_column(String(100))
    utm_campaign: Mapped[str | None] = mapped_column(String(100))

    # Rewards. The "referrer" of a campaign referral is the beneficiary.
    reward_recipient_mode: Mapped[str] = mapped_column(String(30), nullable=False, default="none", server_default=text("'none'"))
    beneficiary_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", name="fk_marketing_campaigns_beneficiary"))
    reward_type: Mapped[str] = mapped_column(String(20), nullable=False, default="fixed_coins", server_default=text("'fixed_coins'"))
    referrer_reward_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    referrer_reward_coins: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    friend_reward_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    friend_reward_coins: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))

    # Qualification. With use_global_qualification the global values are
    # copied into each referral's snapshot when it is accepted.
    use_global_qualification: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    qualification_event: Mapped[str] = mapped_column(String(40), nullable=False, default="paid_call_purchased_coins", server_default=text("'paid_call_purchased_coins'"))
    min_call_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=60, server_default=text("60"))
    qualification_window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default=text("30"))
    claim_window_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=24, server_default=text("24"))
    minimum_beneficiary_account_age_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    min_purchase_coins: Mapped[int | None] = mapped_column(Integer)
    min_purchased_coins_spent: Mapped[int | None] = mapped_column(Integer)

    # Campaign limits. Platform checks (IP velocity, one referral per Google
    # account, no self-referral, no referral after a paid call) always apply.
    fraud_checks_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    max_lifetime_referrals: Mapped[int | None] = mapped_column(Integer)
    max_daily_referrals: Mapped[int | None] = mapped_column(Integer)
    max_network_signups_per_day: Mapped[int | None] = mapped_column(Integer)
    manual_review_threshold_per_day: Mapped[int | None] = mapped_column(Integer)
    hold_all_for_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    # The linked registration bonus (bonus_campaigns.marketing_campaign_id)
    # pays only while this is on and the campaign is active.
    signup_bonus_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))

    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", name="fk_marketing_campaigns_created_by"))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class MarketingCampaignCode(Base):
    """Every public code a campaign has had. Retired codes stay for history."""
    __tablename__ = "marketing_campaign_codes"
    __table_args__ = (
        UniqueConstraint("code", name="uq_marketing_campaign_codes_code"),
        CheckConstraint(f"code ~ '{CODE_PATTERN}'", name="ck_marketing_campaign_codes_format"),
        CheckConstraint(f"code !~ '{USER_CODE_PATTERN}'", name="ck_marketing_campaign_codes_not_user_shape"),
        CheckConstraint("is_active = (retired_at IS NULL)", name="ck_marketing_campaign_codes_retired"),
        Index("uq_marketing_campaign_codes_active", "campaign_id", unique=True, postgresql_where=text("is_active")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_codes_campaign"), nullable=False)
    code: Mapped[str] = mapped_column(String(40), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", name="fk_marketing_campaign_codes_created_by"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MarketingCampaignBatch(Base):
    """A distribution batch, e.g. 500 tea cups in one area: its own utm_content."""
    __tablename__ = "marketing_campaign_batches"
    __table_args__ = (
        UniqueConstraint("campaign_id", "utm_content", name="uq_marketing_campaign_batches_content"),
        CheckConstraint(f"utm_content ~ '{UTM_PATTERN}'", name="ck_marketing_campaign_batches_content"),
        CheckConstraint("quantity_distributed IS NULL OR quantity_distributed >= 0", name="ck_marketing_campaign_batches_quantity"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_batches_campaign"), nullable=False)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    utm_content: Mapped[str] = mapped_column(String(100), nullable=False)
    distribution_location: Mapped[str | None] = mapped_column(String(200))
    quantity_distributed: Mapped[int | None] = mapped_column(Integer)
    notes: Mapped[str | None] = mapped_column(String(500))
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", name="fk_marketing_campaign_batches_created_by"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class MarketingCampaignExpense(Base):
    """Money spent on a campaign, entered by an admin. Voided, never deleted."""
    __tablename__ = "marketing_campaign_expenses"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_marketing_campaign_expenses_amount"),
        CheckConstraint("(voided_at IS NULL) = (voided_by_admin_id IS NULL)", name="ck_marketing_campaign_expenses_void"),
        Index("ix_marketing_campaign_expenses_campaign_date", "campaign_id", "incurred_on"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_expenses_campaign"), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    incurred_on: Mapped[date] = mapped_column(Date, nullable=False)
    category: Mapped[str | None] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", name="fk_marketing_campaign_expenses_created_by"))
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    voided_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", name="fk_marketing_campaign_expenses_voided_by"))
    void_reason: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class MarketingAttribution(Base):
    """The campaign a new account came from, whether or not it earns a reward.

    One row per user. Purchases, paid calls and rewards are read live from
    their own tables for analytics, so nothing here duplicates money data.
    UTM values are as reported by the link and app: labels, never proof.
    """
    __tablename__ = "marketing_attributions"
    __table_args__ = (
        CheckConstraint(_in("source", ATTRIBUTION_SOURCES), name="ck_marketing_attributions_source"),
        CheckConstraint(_in("outcome", ATTRIBUTION_OUTCOMES), name="ck_marketing_attributions_outcome"),
        Index("ix_marketing_attributions_campaign_registered", "campaign_id", "registered_at"),
        Index("ix_marketing_attributions_batch", "batch_id"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", name="fk_marketing_attributions_user"), primary_key=True)
    campaign_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_marketing_attributions_campaign"), nullable=False)
    campaign_code_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("marketing_campaign_codes.id", name="fk_marketing_attributions_code"), nullable=False)
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaign_batches.id", name="fk_marketing_attributions_batch"))
    referral_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("referrals.id", name="fk_marketing_attributions_referral"))
    source: Mapped[str] = mapped_column(String(30), nullable=False)
    outcome: Mapped[str] = mapped_column(String(30), nullable=False)
    utm_source: Mapped[str | None] = mapped_column(String(100))
    utm_medium: Mapped[str | None] = mapped_column(String(100))
    utm_campaign: Mapped[str | None] = mapped_column(String(100))
    utm_content: Mapped[str | None] = mapped_column(String(100))
    first_open_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
