"""Popups shown in the app: offers and alerts written in the admin panel.

Tables:

* ``app_popups``: one popup, with who sees it, when, how often, and the app
  screen its button opens.
* ``app_popup_views``: one row per user and popup: when they last saw it and
  how often they saw and tapped it. Drives "once" and "once a day" and the
  counts shown in the admin panel.
"""
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

POPUP_AUDIENCES = ("everyone", "hosts", "callers", "user")
POPUP_PLATFORMS = ("all", "android", "ios")
POPUP_FREQUENCIES = ("once", "daily", "every_open")
POPUP_STYLES = ("offer", "alert")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ",".join(f"'{value}'" for value in values) + ")"


class AppPopup(Base):
    __tablename__ = "app_popups"
    __table_args__ = (
        CheckConstraint(_in("audience", POPUP_AUDIENCES), name="ck_app_popups_audience"),
        CheckConstraint(_in("platform", POPUP_PLATFORMS), name="ck_app_popups_platform"),
        CheckConstraint(_in("frequency", POPUP_FREQUENCIES), name="ck_app_popups_frequency"),
        CheckConstraint(_in("style", POPUP_STYLES), name="ck_app_popups_style"),
        CheckConstraint("audience <> 'user' OR target_user_id IS NOT NULL", name="ck_app_popups_user_target"),
        CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_app_popups_window"),
        Index("ix_app_popups_live", "is_active", "starts_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    # offer: coin-gold card with a highlight line; alert: a plain notice.
    style: Mapped[str] = mapped_column(String(10), nullable=False, default="alert", server_default="alert")
    kicker: Mapped[str | None] = mapped_column(String(30))
    title: Mapped[str] = mapped_column(String(60), nullable=False)
    message: Mapped[str | None] = mapped_column(String(240))
    # Short, large line, e.g. "1,200 coins" or "20% extra".
    highlight: Mapped[str | None] = mapped_column(String(40))
    image_url: Mapped[str | None] = mapped_column(String(500))
    button_label: Mapped[str] = mapped_column(String(24), nullable=False)
    link: Mapped[str] = mapped_column(String(120), nullable=False)
    show_countdown: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    platform: Mapped[str] = mapped_column(String(10), nullable=False, default="all", server_default="all")
    target_user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE")
    )
    frequency: Mapped[str] = mapped_column(String(12), nullable=False, default="once", server_default="once")
    # Higher shows first when several popups are due at once.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL")
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AppPopupView(Base):
    __tablename__ = "app_popup_views"

    popup_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("app_popups.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    view_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    tap_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_tapped_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
