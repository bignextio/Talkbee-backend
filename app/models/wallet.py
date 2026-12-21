"""Integer coin wallet for a TalkBee account."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class Wallet(Base):
    __tablename__ = "wallets"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_wallets_user_id"),
        CheckConstraint("balance_coins >= 0", name="ck_wallets_balance_coins_nonnegative"),
        CheckConstraint(
            "promo_balance_coins >= 0 AND promo_balance_coins <= balance_coins",
            name="ck_wallets_promo_balance_within_balance",
        ),
        Index("ix_wallets_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", name="fk_wallets_user_id_users"), nullable=False)
    # Total spendable coins, promotional ones included.
    balance_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    # The promotional part of balance_coins (bonus coins); spent first, can expire.
    promo_balance_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
