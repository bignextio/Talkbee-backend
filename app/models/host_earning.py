"""Coin-denominated host earnings allocated by call billing."""
import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class HostEarning(Base):
    __tablename__ = "host_earnings"
    __table_args__ = (
        UniqueConstraint("call_id", "billing_interval", name="uq_host_earnings_call_interval"),
        CheckConstraint("billing_interval >= 0", name="ck_host_earnings_interval_nonnegative"),
        CheckConstraint("coins_earned >= 0", name="ck_host_earnings_coins_nonnegative"),
        CheckConstraint("status IN ('pending','available','reversed')", name="ck_host_earnings_status"),
        Index("ix_host_earnings_host_status", "host_id", "status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hosts.id", name="fk_host_earnings_host_id"), nullable=False)
    call_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("calls.id", name="fk_host_earnings_call_id"), nullable=False)
    billing_interval: Mapped[int] = mapped_column(Integer, nullable=False)
    coins_earned: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending", server_default=text("'pending'"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
