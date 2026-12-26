"""Which app versions are current and which are still supported, per platform.

``app_version_policies`` has one row for android and one for ios, set in the
admin panel. The app reads its row on startup (``GET /api/v1/app/version``)
and the API refuses requests from versions below the supported minimum.
"""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Integer, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

APP_PLATFORMS = ("android", "ios")


class AppVersionPolicy(Base):
    __tablename__ = "app_version_policies"
    __table_args__ = (
        CheckConstraint("platform IN ('android','ios')", name="ck_app_version_policies_platform"),
        CheckConstraint("latest_build >= 0 AND min_supported_build >= 0", name="ck_app_version_policies_builds"),
    )

    platform: Mapped[str] = mapped_column(String(10), primary_key=True)
    # The newest release in the store, e.g. "1.0.1" and build 98.
    latest_version: Mapped[str] = mapped_column(String(20), nullable=False, default="1.0.0", server_default="1.0.0")
    latest_build: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Older than this must update before using the app or the API.
    min_supported_version: Mapped[str] = mapped_column(
        String(20), nullable=False, default="1.0.0", server_default="1.0.0"
    )
    min_supported_build: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    # Every version below the latest must update (not only below the minimum).
    force_update: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    # Off: the app never prompts and the API never refuses, whatever the numbers.
    update_enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    store_url: Mapped[str | None] = mapped_column(String(300))
    release_title: Mapped[str | None] = mapped_column(String(80))
    release_notes: Mapped[str | None] = mapped_column(String(1000))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", ondelete="SET NULL")
    )
