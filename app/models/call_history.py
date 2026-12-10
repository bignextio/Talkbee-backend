"""Denormalized terminal call records used by participant history APIs."""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class CallHistory(Base):
    __tablename__ = "call_history"
    __table_args__ = (
        UniqueConstraint("call_id", name="uq_call_history_call_id"),
        CheckConstraint("call_type IN ('audio', 'video')", name="ck_call_history_call_type"),
        CheckConstraint("call_status IN ('completed', 'missed', 'rejected', 'cancelled', 'failed')", name="ck_call_history_call_status"),
        CheckConstraint("duration_seconds >= 0", name="ck_call_history_duration_nonnegative"),
        Index("ix_call_history_caller_created", "caller_id", "created_at"),
        Index("ix_call_history_host_created", "host_id", "created_at"),
        Index("ix_call_history_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    call_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False)
    caller_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"), nullable=False)
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hosts.id"), nullable=False)
    call_type: Mapped[str] = mapped_column(String(20), nullable=False)
    call_status: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
