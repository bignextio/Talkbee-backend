"""Pending coin purchases and their package snapshots."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CoinPurchase(Base):
    __tablename__ = "coin_purchases"
    __table_args__ = (
        UniqueConstraint(
            "purchase_reference",
            name="uq_coin_purchases_purchase_reference",
        ),
        UniqueConstraint(
            "provider_order_id",
            name="uq_coin_purchases_provider_order_id",
        ),
        UniqueConstraint(
            "provider_payment_id",
            name="uq_coin_purchases_provider_payment_id",
        ),
        CheckConstraint(
            "payment_status IN ('pending', 'paid', 'failed', 'refunded')",
            name="ck_coin_purchases_payment_status",
        ),
        CheckConstraint(
            "total_coins = coin_amount + bonus_coins",
            name="ck_coin_purchases_total_coins",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", name="fk_coin_purchases_user_id_users"),
        nullable=False,
    )
    package_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "coin_packages.id",
            name="fk_coin_purchases_package_id_coin_packages",
        ),
        nullable=False,
    )
    purchase_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    coin_amount: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    total_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(10), nullable=False)
    payment_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
    )
    payment_provider: Mapped[str | None] = mapped_column(String(30), nullable=True)
    provider_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    provider_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )