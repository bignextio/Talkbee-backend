"""Referral attribution and auditable rewards in the existing coin wallet."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ReferralCode(Base):
    __tablename__ = "referral_codes"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_referral_codes_user"),
        UniqueConstraint("referral_code", name="uq_referral_codes_code"),
        CheckConstraint("referral_code ~ '^[A-Z0-9]{10}$'", name="ck_referral_codes_format"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    referral_code: Mapped[str] = mapped_column(String(10), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Referral(Base):
    __tablename__ = "referrals"
    __table_args__ = (
        UniqueConstraint("referred_user_id", name="uq_referrals_referred_user"),
        CheckConstraint("referrer_user_id <> referred_user_id", name="ck_referrals_not_self"),
        # Organic referrals belong to a user's code; campaign referrals to a
        # campaign code, with the rules that applied when they were accepted.
        CheckConstraint(
            "(campaign_id IS NULL AND referral_code IS NOT NULL AND referrer_user_id IS NOT NULL"
            " AND campaign_code_id IS NULL AND rules_snapshot IS NULL)"
            " OR (campaign_id IS NOT NULL AND referral_code IS NULL AND campaign_code_id IS NOT NULL"
            " AND rules_snapshot IS NOT NULL)",
            name="ck_referrals_kind",
        ),
        CheckConstraint("status IN ('pending','registered','qualified','rewarded','rejected','expired')", name="ck_referrals_status"),
        CheckConstraint(
            "attribution_source IS NULL OR attribution_source IN ('install_referrer','link','manual','signup','legacy_utm')",
            name="ck_referrals_attribution_source",
        ),
        Index("ix_referrals_referrer_created", "referrer_user_id", "created_at"),
        Index("ix_referrals_status_created", "status", "created_at"),
        Index("ix_referrals_campaign_created", "campaign_id", "created_at", postgresql_where=text("campaign_id IS NOT NULL")),
        Index("ix_referrals_ip_created", "ip_hash", "created_at", postgresql_where=text("ip_hash IS NOT NULL")),
        Index(
            "uq_referrals_referred_identity", "referred_identity_hash", unique=True,
            postgresql_where=text("referred_identity_hash IS NOT NULL"),
        ),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    # The user who earns the referrer reward: the code owner for organic
    # referrals, the campaign beneficiary (or nobody) for campaign referrals.
    referrer_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    referred_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    # Organic referrals only; campaign referrals use campaign_code_id.
    referral_code: Mapped[str | None] = mapped_column(String(10), ForeignKey("referral_codes.referral_code"))
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_referrals_campaign"))
    campaign_code_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaign_codes.id", name="fk_referrals_campaign_code"))
    campaign_batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaign_batches.id", name="fk_referrals_campaign_batch"))
    # Campaign rewards and qualification as they were when accepted.
    rules_snapshot: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="registered", server_default=text("'registered'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attribution_source: Mapped[str | None] = mapped_column(String(30))
    attribution_campaign: Mapped[str | None] = mapped_column(String(100))
    rewarded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(String(60))
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    flagged: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    flag_reasons: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    ip_hash: Mapped[str | None] = mapped_column(String(64))
    referred_identity_hash: Mapped[str | None] = mapped_column(String(64))
    reviewed_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class ReferralSettings(Base):
    """Admin-editable program configuration; a single row with id 1."""
    __tablename__ = "referral_settings"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_referral_settings_singleton"),
        CheckConstraint("referrer_reward_coins > 0 AND referred_user_reward_coins > 0", name="ck_referral_settings_rewards"),
        CheckConstraint("max_referrals_per_user IS NULL OR max_referrals_per_user > 0", name="ck_referral_settings_max_referrals"),
        CheckConstraint("minimum_account_age_days >= 0", name="ck_referral_settings_account_age"),
        CheckConstraint(
            "qualification_event IN ('paid_call_purchased_coins','paid_call','first_purchase')",
            name="ck_referral_settings_qualification_event",
        ),
        CheckConstraint("min_call_seconds >= 0", name="ck_referral_settings_min_call"),
        CheckConstraint("claim_window_hours > 0 AND qualification_window_days > 0", name="ck_referral_settings_windows"),
        CheckConstraint(
            "max_attributions_per_ip_per_day > 0 AND max_referrals_per_referrer_per_day > 0",
            name="ck_referral_settings_velocity",
        ),
        CheckConstraint(
            "campaign_end_at IS NULL OR campaign_start_at IS NULL OR campaign_end_at > campaign_start_at",
            name="ck_referral_settings_campaign_dates",
        ),
    )
    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    referrer_reward_coins: Mapped[int] = mapped_column(Integer, nullable=False)
    referred_user_reward_coins: Mapped[int] = mapped_column(Integer, nullable=False)
    max_referrals_per_user: Mapped[int | None] = mapped_column(Integer)
    minimum_account_age_days: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    qualification_event: Mapped[str] = mapped_column(String(40), nullable=False)
    min_call_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    claim_window_hours: Mapped[int] = mapped_column(Integer, nullable=False)
    qualification_window_days: Mapped[int] = mapped_column(Integer, nullable=False, default=30, server_default=text("30"))
    campaign_start_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    campaign_end_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    max_attributions_per_ip_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=5, server_default=text("5"))
    max_referrals_per_referrer_per_day: Mapped[int] = mapped_column(Integer, nullable=False, default=10, server_default=text("10"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


REFERRAL_EVENT_TYPES = (
    "link_created", "link_shared", "link_opened", "first_open", "install_attributed",
    "registration_completed", "qualified", "reward_credited", "rejected", "expired",
)


class ReferralEvent(Base):
    """Funnel analytics. Link opens are clicks, never counted as installs."""
    __tablename__ = "referral_events"
    __table_args__ = (
        CheckConstraint(
            "event_type IN (" + ",".join(f"'{e}'" for e in REFERRAL_EVENT_TYPES) + ")",
            name="ck_referral_events_type",
        ),
        Index("ix_referral_events_type_created", "event_type", "created_at"),
        Index("ix_referral_events_code_created", "referral_code", "created_at"),
        Index("ix_referral_events_referral", "referral_id"),
        Index(
            "uq_referral_events_link_created_user", "user_id", unique=True,
            postgresql_where=text("event_type = 'link_created'"),
        ),
        # An install's first open counts once, however often the app starts.
        Index(
            "uq_referral_events_first_open_visitor", "visitor_hash", unique=True,
            postgresql_where=text("event_type = 'first_open'"),
        ),
        Index("ix_referral_events_campaign_type_created", "campaign_id", "event_type", "created_at",
              postgresql_where=text("campaign_id IS NOT NULL")),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    referral_code: Mapped[str | None] = mapped_column(String(40))
    referral_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("referrals.id"))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    channel: Mapped[str | None] = mapped_column(String(30))
    campaign_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaigns.id", name="fk_referral_events_campaign"))
    batch_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("marketing_campaign_batches.id", name="fk_referral_events_batch"))
    utm_source: Mapped[str | None] = mapped_column(String(100))
    utm_medium: Mapped[str | None] = mapped_column(String(100))
    utm_campaign: Mapped[str | None] = mapped_column(String(100))
    utm_content: Mapped[str | None] = mapped_column(String(100))
    # Keyed hash of a click's visitor or an app install; never a raw value.
    visitor_hash: Mapped[str | None] = mapped_column(String(64))
    # Link clicks only, from the Worker: where the visitor came from (see
    # CLICK_SOURCES), their device and Cloudflare's approximate location.
    click_source: Mapped[str | None] = mapped_column(String(20))
    referrer_host: Mapped[str | None] = mapped_column(String(100))
    device: Mapped[str | None] = mapped_column(String(10))
    country: Mapped[str | None] = mapped_column(String(2))
    region: Mapped[str | None] = mapped_column(String(80))
    city: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


CLICK_SOURCES = (
    "instagram", "facebook", "whatsapp", "telegram", "x", "linkedin", "snapchat", "youtube", "google",
    "email", "other_app", "other_website", "direct",
)
CLICK_DEVICES = ("android", "ios", "desktop", "other")
CLICK_FIELDS = ("click_source", "referrer_host", "device", "country", "region", "city")


class ReferralReward(Base):
    __tablename__ = "referral_rewards"
    __table_args__ = (
        UniqueConstraint("referral_id", "reward_type", name="uq_referral_rewards_role"),
        UniqueConstraint("wallet_transaction_id", name="uq_referral_rewards_transaction"),
        CheckConstraint("coins > 0", name="ck_referral_rewards_coins_positive"),
        CheckConstraint("reward_type IN ('referrer','referred')", name="ck_referral_rewards_type"),
        CheckConstraint("status IN ('pending','credited','rejected')", name="ck_referral_rewards_status"),
        CheckConstraint("(status = 'credited') = (wallet_transaction_id IS NOT NULL)", name="ck_referral_rewards_credited_transaction"),
        Index("ix_referral_rewards_user_created", "user_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    referral_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("referrals.id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reward_type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    wallet_transaction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallet_transactions.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
