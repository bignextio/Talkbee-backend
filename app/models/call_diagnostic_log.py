"""Diagnostic log lines that each phone records during a call.

Both apps in a call (caller and host) upload what happened on their side:
permission results, connection steps, media errors, app lifecycle. Support
reads both sides of the same call together to see which phone failed.

Rows are written only by the participant's own app, are deduplicated by
``(session_id, seq)`` so a retried upload never duplicates a line, and are
deleted after the retention period. Messages are redacted by the app and
again by the backend; they never contain tokens.
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

ROLES = ("caller", "host")
LEVELS = ("debug", "info", "warning", "error")
PLATFORMS = ("android", "ios", "other")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ",".join(f"'{value}'" for value in values) + ")"


class CallDiagnosticLog(Base):
    __tablename__ = "call_diagnostic_logs"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_call_diagnostic_logs_session_seq"),
        CheckConstraint(_in("role", ROLES), name="ck_call_diagnostic_logs_role"),
        CheckConstraint(_in("level", LEVELS), name="ck_call_diagnostic_logs_level"),
        CheckConstraint(_in("platform", PLATFORMS), name="ck_call_diagnostic_logs_platform"),
        CheckConstraint("seq >= 0", name="ck_call_diagnostic_logs_seq"),
        Index("ix_call_diagnostic_logs_call_time", "call_id", "logged_at"),
        Index("ix_call_diagnostic_logs_user_created", "user_id", "created_at"),
        Index("ix_call_diagnostic_logs_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    call_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("calls.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    role: Mapped[str] = mapped_column(String(10), nullable=False)
    # One call screen on one phone; a phone that reopens the call gets a new one.
    session_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    level: Mapped[str] = mapped_column(String(10), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # The phone's clock: lines from one phone keep their order; the two
    # phones' clocks may differ by a few seconds.
    logged_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    platform: Mapped[str] = mapped_column(String(10), nullable=False)
    os_version: Mapped[str | None] = mapped_column(String(120), nullable=True)
    app_version: Mapped[str | None] = mapped_column(String(40), nullable=True)
    device_model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
