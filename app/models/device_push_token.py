"""Push notification tokens of signed-in devices (incoming calls in the background)."""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PUSH_PLATFORMS = ("android", "ios")
# fcm: Firebase Cloud Messaging token. voip: Apple PushKit token (iPhone CallKit).
PUSH_KINDS = ("fcm", "voip")


class DevicePushToken(Base):
    __tablename__ = "device_push_tokens"
    __table_args__ = (
        CheckConstraint(f"platform IN {PUSH_PLATFORMS!r}", name="ck_device_push_tokens_platform"),
        CheckConstraint(f"kind IN {PUSH_KINDS!r}", name="ck_device_push_tokens_kind"),
        CheckConstraint("kind <> 'voip' OR platform = 'ios'", name="ck_device_push_tokens_voip_ios"),
        Index("uq_device_push_tokens_kind_token", "kind", "token", unique=True),
        Index("ix_device_push_tokens_user", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    platform: Mapped[str] = mapped_column(String(10), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)
    token: Mapped[str] = mapped_column(String(4096), nullable=False)
    app_version: Mapped[str | None] = mapped_column(String(40))
    failure_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
