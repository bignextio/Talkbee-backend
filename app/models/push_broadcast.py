"""Push notifications an admin sends from the admin panel.

One row per send: what it said, who it was for, and how many phones it
reached. The phones' push tokens are never stored here.
"""
import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

AUDIENCES = ("everyone", "hosts", "callers", "user")
PLATFORMS = ("all", "android", "ios")
STATUSES = ("sending", "sent", "failed")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ",".join(f"'{value}'" for value in values) + ")"


class PushBroadcast(Base):
    __tablename__ = "push_broadcasts"
    __table_args__ = (
        CheckConstraint(_in("audience", AUDIENCES), name="ck_push_broadcasts_audience"),
        CheckConstraint(_in("platform", PLATFORMS), name="ck_push_broadcasts_platform"),
        CheckConstraint(_in("status", STATUSES), name="ck_push_broadcasts_status"),
        CheckConstraint("audience <> 'user' OR target_user_id IS NOT NULL", name="ck_push_broadcasts_user_target"),
        Index("ix_push_broadcasts_created", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    title: Mapped[str] = mapped_column(String(65), nullable=False)
    body: Mapped[str] = mapped_column(String(240), nullable=False)
    link: Mapped[str | None] = mapped_column(String(120))
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    platform: Mapped[str] = mapped_column(String(10), nullable=False, default="all", server_default="all")
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    status: Mapped[str] = mapped_column(String(10), nullable=False, default="sending", server_default="sending")
    user_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    device_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    sent_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    failed_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    dead_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admin_users.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
