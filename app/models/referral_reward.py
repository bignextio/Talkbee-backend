"""Referral reward records linked to the TalkBee wallet ledger."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ReferralReward(Base):
    """Track coins awarded to participants in a referral."""

    __tablename__ = "referral_rewards"

    __table_args__ = (
        UniqueConstraint(
            "referral_id",
            "reward_type",
            name="uq_referral_rewards_referral_type",
        ),
        UniqueConstraint(
            "wallet_transaction_id",
            name="uq_referral_rewards_wallet_transaction",
        ),
        CheckConstraint(
            "coins > 0",
            name="ck_referral_rewards_coins_positive",
        ),
        CheckConstraint(
            "reward_type IN ('referrer', 'referred')",
            name="ck_referral_rewards_type",
        ),
        CheckConstraint(
            "status IN ('pending', 'credited', 'failed')",
            name="ck_referral_rewards_status",
        ),
        CheckConstraint(
            "(status = 'credited' AND "
            "wallet_transaction_id IS NOT NULL) OR "
            "(status <> 'credited' AND "
            "wallet_transaction_id IS NULL)",
            name="ck_referral_rewards_transaction_status",
        ),
        Index(
            "ix_referral_rewards_user_created",
            "user_id",
            "created_at",
        ),
        Index(
            "ix_referral_rewards_status",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    referral_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "referrals.id",
            name="fk_referral_rewards_referral_id",
        ),
        nullable=False,
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_referral_rewards_user_id",
        ),
        nullable=False,
    )

    coins: Mapped[int] = mapped_column(
        BigInteger,
        nullable=False,
    )

    reward_type: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )

    wallet_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "wallet_transactions.id",
            name="fk_referral_rewards_wallet_transaction",
        ),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )