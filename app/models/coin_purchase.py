"""Pending coin purchases and their package (and personalized offer) snapshots."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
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
        # Composite target prevents a purchase and its invoice having different owners.
        UniqueConstraint("id", "user_id", name="uq_coin_purchases_id_user"),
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
            "total_coins = coin_amount + bonus_coins + offer_bonus_coins",
            name="ck_coin_purchases_total_coins",
        ),
        CheckConstraint(
            "offer_bonus_coins >= 0",
            name="ck_coin_purchases_offer_bonus_nonnegative",
        ),
        CheckConstraint(
            "amount > 0",
            name="ck_coin_purchases_amount_positive",
        ),
        CheckConstraint(
            "(personalized_offer_id IS NULL AND offer_bonus_coins = 0 AND original_amount IS NULL)"
            " OR (personalized_offer_id IS NOT NULL AND original_amount IS NOT NULL"
            " AND amount <= original_amount)",
            name="ck_coin_purchases_offer_snapshot",
        ),
        # A personalized offer can be paid for at most once.
        Index(
            "uq_coin_purchases_paid_offer",
            "personalized_offer_id",
            unique=True,
            postgresql_where=text("payment_status = 'paid' AND personalized_offer_id IS NOT NULL"),
            sqlite_where=text("payment_status = 'paid' AND personalized_offer_id IS NOT NULL"),
        ),
        Index("ix_coin_purchases_user_status_paid", "user_id", "payment_status", "paid_at"),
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
    # Bonus that comes with the package itself.
    bonus_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Extra bonus from a personalized offer; credited as its own ledger entry.
    offer_bonus_coins: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Price charged. For offer purchases this is the offer's final price.
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    # Package price before the offer discount (offer purchases only).
    original_amount: Mapped[Decimal | None] = mapped_column(Numeric(10, 2), nullable=True)
    personalized_offer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        # Plain column FK; the constraint is created in the migration with
        # use_alter because user_personalized_offers also references purchases.
        ForeignKey(
            "user_personalized_offers.id",
            name="fk_coin_purchases_personalized_offer_id",
            use_alter=True,
        ),
        nullable=True,
    )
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
