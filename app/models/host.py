"""Host model for TalkBee audio and video hosting."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.call import Call


class Host(Base):
    __tablename__ = "hosts"

    __table_args__ = (
        UniqueConstraint("user_id", name="uq_hosts_user_id"),
        CheckConstraint(
            "NOT is_active OR audio_enabled OR video_enabled",
            name="ck_hosts_active_requires_media",
        ),
        CheckConstraint("audio_coins_per_minute IS NULL OR audio_coins_per_minute > 0", name="ck_hosts_audio_rate_positive"),
        CheckConstraint("video_coins_per_minute IS NULL OR video_coins_per_minute > 0", name="ck_hosts_video_rate_positive"),
        Index("ix_hosts_is_active", "is_active"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id"),
        nullable=False,
    )

    display_name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    profile_picture: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
    )

    audio_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=text("true"),
    )

    video_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    audio_coins_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)
    video_coins_per_minute: Mapped[int | None] = mapped_column(Integer, nullable=True)

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    user: Mapped["User"] = relationship(
        "User",
        back_populates="host",
    )
    calls: Mapped[list["Call"]] = relationship(
        "Call",
        foreign_keys="Call.host_id",
        back_populates="host",
    )
