"""Referral attribution and auditable rewards in the existing coin wallet."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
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
        CheckConstraint("status IN ('pending','registered','qualified','rewarded','rejected')", name="ck_referrals_status"),
        Index("ix_referrals_referrer_created", "referrer_user_id", "created_at"),
    )
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    referrer_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    referred_user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"), nullable=False)
    referral_code: Mapped[str] = mapped_column(String(10), ForeignKey("referral_codes.referral_code"), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="registered", server_default=text("'registered'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    qualified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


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
