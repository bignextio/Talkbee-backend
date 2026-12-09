"""Database model and category values for user and host reports."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class ReportReason(str, enum.Enum):
    """Supported report categories."""

    HARASSMENT = "harassment"
    ABUSIVE_LANGUAGE = "abusive_language"
    INAPPROPRIATE_BEHAVIOR = "inappropriate_behavior"
    SPAM = "spam"
    FRAUD = "fraud"
    FAKE_PROFILE = "fake_profile"
    UNDERAGE_USER = "underage_user"
    OTHER = "other"


class ReportStatus(str, enum.Enum):
    """Supported report review statuses."""

    PENDING = "pending"
    UNDER_REVIEW = "under_review"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"


class UserReport(Base):
    """Report submitted against an Emotalker user or host."""

    __tablename__ = "user_reports"

    __table_args__ = (
        CheckConstraint(
            "reporter_id <> reported_user_id",
            name="ck_user_reports_no_self_report",
        ),
        CheckConstraint(
            "reason IN ("
            "'harassment', "
            "'abusive_language', "
            "'inappropriate_behavior', "
            "'spam', "
            "'fraud', "
            "'fake_profile', "
            "'underage_user', "
            "'other'"
            ")",
            name="ck_user_reports_valid_reason",
        ),
        CheckConstraint(
            "status IN ("
            "'pending', "
            "'under_review', "
            "'resolved', "
            "'dismissed'"
            ")",
            name="ck_user_reports_valid_status",
        ),
        Index(
            "ix_user_reports_reporter_created",
            "reporter_id",
            "created_at",
        ),
        Index(
            "ix_user_reports_reported_created",
            "reported_user_id",
            "created_at",
        ),
        Index(
            "ix_user_reports_status_created",
            "status",
            "created_at",
        ),
        Index(
            "ix_user_reports_reason_created",
            "reason",
            "created_at",
        ),
        Index(
            "ix_user_reports_call_id",
            "call_id",
        ),
        Index(
            "ix_user_reports_created_at",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    reporter_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_user_reports_reporter_id_users",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    reported_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_user_reports_reported_user_id_users",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    call_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "calls.id",
            name="fk_user_reports_call_id_calls",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )

    reason: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
    )

    description: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=ReportStatus.PENDING.value,
        server_default=ReportStatus.PENDING.value,
    )

    admin_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )

    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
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