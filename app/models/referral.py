"""Referral attribution and qualification records for TalkBee."""

import uuid
from datetime import datetime

from sqlalchemy import (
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


class Referral(Base):
    """Track a referral between an existing user and a new user."""

    __tablename__ = "referrals"

    __table_args__ = (
        UniqueConstraint(
            "referred_user_id",
            name="uq_referrals_referred_user_id",
        ),
        CheckConstraint(
            "referrer_user_id <> referred_user_id",
            name="ck_referrals_no_self_referral",
        ),
        CheckConstraint(
            "status IN ('pending', 'registered', "
            "'qualified', 'rewarded', 'rejected')",
            name="ck_referrals_status",
        ),
        CheckConstraint(
            "status NOT IN ('qualified', 'rewarded') "
            "OR qualified_at IS NOT NULL",
            name="ck_referrals_qualification_timestamp",
        ),
        Index(
            "ix_referrals_referrer_created",
            "referrer_user_id",
            "created_at",
        ),
        Index(
            "ix_referrals_referral_code",
            "referral_code",
        ),
        Index(
            "ix_referrals_status",
            "status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    referrer_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_referrals_referrer_user_id_users",
        ),
        nullable=False,
    )

    referred_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_referrals_referred_user_id_users",
        ),
        nullable=False,
    )

    referral_code: Mapped[str] = mapped_column(
        String(32),
        ForeignKey(
            "referral_codes.referral_code",
            name="fk_referrals_referral_code",
        ),
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    qualified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )