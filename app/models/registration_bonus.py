"""First-registration bonus coins: configuration, grants and signup attribution.

* ``bonus_campaigns``: the global default (``campaign_code`` NULL) and
  campaign-specific overrides, edited from the admin dashboard.
* ``bonus_grants``: one row per credited bonus. It is the bonus ledger and
  the promotional coin lot: ``coins_remaining`` is spent before purchased
  coins and expires at ``expires_at``. Unique per user and per Google
  identity, so a bonus is never credited twice.
* ``user_signup_attributions``: the campaign a new user arrived with and the
  state of their bonus. ``pending`` rows are retried on later sign-ins.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

BONUS_TYPES = ("registration",)
SIGNUP_BONUS_STATUSES = ("pending", "credited", "not_eligible")


class BonusCampaign(Base):
    __tablename__ = "bonus_campaigns"
    __table_args__ = (
        CheckConstraint("bonus_type IN ('registration')", name="ck_bonus_campaigns_type"),
        CheckConstraint("bonus_coins > 0", name="ck_bonus_campaigns_coins_positive"),
        CheckConstraint("validity_days > 0", name="ck_bonus_campaigns_validity_positive"),
        CheckConstraint("max_recipients IS NULL OR max_recipients > 0", name="ck_bonus_campaigns_max_recipients"),
        CheckConstraint("max_total_coins IS NULL OR max_total_coins > 0", name="ck_bonus_campaigns_max_total_coins"),
        CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_bonus_campaigns_dates"),
        CheckConstraint("recipients_count >= 0 AND coins_distributed >= 0", name="ck_bonus_campaigns_counters"),
        # One campaign per code and type; one global default per type.
        UniqueConstraint("bonus_type", "campaign_code", name="uq_bonus_campaigns_type_code"),
        Index(
            "uq_bonus_campaigns_one_default",
            "bonus_type",
            unique=True,
            postgresql_where=text("campaign_code IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    bonus_type: Mapped[str] = mapped_column(String(30), nullable=False, default="registration", server_default=text("'registration'"))
    campaign_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    bonus_coins: Mapped[int] = mapped_column(Integer, nullable=False)
    validity_days: Mapped[int] = mapped_column(Integer, nullable=False)
    starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    max_recipients: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_total_coins: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    min_app_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    notification_message: Mapped[str] = mapped_column(String(500), nullable=False)
    recipients_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    coins_distributed: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    # Set for a campaign's sign-up bonus: managed from the marketing campaign.
    marketing_campaign_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("marketing_campaigns.id", name="fk_bonus_campaigns_marketing_campaign"), unique=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class BonusGrant(Base):
    __tablename__ = "bonus_grants"
    __table_args__ = (
        CheckConstraint("bonus_type IN ('registration')", name="ck_bonus_grants_type"),
        CheckConstraint("coins_granted > 0", name="ck_bonus_grants_coins_positive"),
        CheckConstraint(
            "coins_remaining >= 0 AND coins_expired >= 0 AND coins_remaining + coins_expired <= coins_granted",
            name="ck_bonus_grants_coin_balance",
        ),
        UniqueConstraint("user_id", "bonus_type", name="uq_bonus_grants_user_type"),
        UniqueConstraint("identity_hash", "bonus_type", name="uq_bonus_grants_identity_type"),
        UniqueConstraint("wallet_transaction_id", name="uq_bonus_grants_wallet_transaction"),
        Index("ix_bonus_grants_campaign_created", "campaign_id", "created_at"),
        Index("ix_bonus_grants_created", "created_at"),
        # Unspent lots, oldest expiry first, for spending and expiry sweeps.
        Index(
            "ix_bonus_grants_wallet_open_expiry",
            "wallet_id",
            "expires_at",
            postgresql_where=text("coins_remaining > 0"),
        ),
        Index(
            "ix_bonus_grants_open_expiry",
            "expires_at",
            postgresql_where=text("coins_remaining > 0"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", name="fk_bonus_grants_user_id_users"), nullable=False)
    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", name="fk_bonus_grants_wallet_id_wallets"), nullable=False)
    bonus_type: Mapped[str] = mapped_column(String(30), nullable=False, default="registration", server_default=text("'registration'"))
    campaign_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("bonus_campaigns.id", name="fk_bonus_grants_campaign_id_bonus_campaigns"), nullable=False)
    # Code the user was attributed to, even if the global default paid out.
    attributed_campaign_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # SHA-256 of the Google account ID: survives admin anonymisation of the user row.
    identity_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    coins_granted: Mapped[int] = mapped_column(BigInteger, nullable=False)
    coins_remaining: Mapped[int] = mapped_column(BigInteger, nullable=False)
    coins_expired: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    description: Mapped[str] = mapped_column(String(255), nullable=False)
    notification_message: Mapped[str] = mapped_column(String(500), nullable=False)
    wallet_transaction_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallet_transactions.id", name="fk_bonus_grants_wallet_transaction_id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class UserSignupAttribution(Base):
    __tablename__ = "user_signup_attributions"
    __table_args__ = (
        CheckConstraint("bonus_status IN ('pending','credited','not_eligible')", name="ck_user_signup_attributions_status"),
        Index("ix_user_signup_attributions_code", "campaign_code"),
        Index(
            "ix_user_signup_attributions_pending",
            "user_id",
            postgresql_where=text("bonus_status = 'pending'"),
        ),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", name="fk_user_signup_attributions_user_id_users"), primary_key=True)
    campaign_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    source: Mapped[str | None] = mapped_column(String(30), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(20), nullable=True)
    bonus_status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    bonus_reason: Mapped[str | None] = mapped_column(String(40), nullable=True)
    registered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
