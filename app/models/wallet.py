"""Caller coin balance."""
import uuid
from sqlalchemy import CheckConstraint, ForeignKey, Integer, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column
from app.core.database import Base

class Wallet(Base):
    __tablename__ = "wallets"
    __table_args__ = (CheckConstraint("coin_balance >= 0", name="ck_wallets_coin_balance_nonnegative"),)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), primary_key=True)
    coin_balance: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
