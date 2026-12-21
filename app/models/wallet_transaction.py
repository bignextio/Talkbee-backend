"""Append-only financial ledger for wallet coin changes."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletTransaction(Base):
    __tablename__ = "wallet_transactions"
    __table_args__ = (
        CheckConstraint("transaction_type IN ('debit','credit','refund','purchase','registration_bonus','promo_expiry')", name="ck_wallet_transactions_type"),
        CheckConstraint("amount_coins > 0", name="ck_wallet_transactions_amount_positive"),
        CheckConstraint("balance_before >= 0 AND balance_after >= 0", name="ck_wallet_transactions_balances_nonnegative"),
        CheckConstraint("(transaction_type IN ('debit','promo_expiry') AND balance_after = balance_before - amount_coins) OR (transaction_type NOT IN ('debit','promo_expiry') AND balance_after = balance_before + amount_coins)", name="ck_wallet_transactions_balance_delta"),
        CheckConstraint("promo_coins >= 0 AND promo_coins <= amount_coins", name="ck_wallet_transactions_promo_coins"),
        UniqueConstraint("idempotency_key", name="uq_wallet_transactions_idempotency_key"),
        Index("ix_wallet_transactions_user_created", "user_id", "created_at"),
        Index("ix_wallet_transactions_call_id", "call_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    wallet_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("wallets.id", name="fk_wallet_transactions_wallet_id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", name="fk_wallet_transactions_user_id"), nullable=False)
    call_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("calls.id", name="fk_wallet_transactions_call_id"), nullable=True)
    transaction_type: Mapped[str] = mapped_column(String(30), nullable=False)
    amount_coins: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # How many of amount_coins were promotional (bonus) coins.
    promo_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    balance_before: Mapped[int] = mapped_column(BigInteger, nullable=False)
    balance_after: Mapped[int] = mapped_column(BigInteger, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255))
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
