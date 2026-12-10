
"""Audit records for administrator report moderation actions."""

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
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


class ModerationAction(str, enum.Enum):
    """Supported administrator moderation actions."""

    DISMISS = "dismiss"
    WARNING = "warning"
    TEMPORARY_SUSPENSION = "temporary_suspension"
    PERMANENT_DEACTIVATION = "permanent_deactivation"
    CLOSE = "close"


class ReportAuditAction(str, enum.Enum):
    """Supported administrator report audit actions."""

    REVIEW_UPDATE = "review_update"
    DISMISS = "dismiss"
    WARNING = "warning"
    TEMPORARY_SUSPENSION = "temporary_suspension"
    PERMANENT_DEACTIVATION = "permanent_deactivation"
    CLOSE = "close"


class ReportModerationAction(Base):
    """Historical record of an administrator report action."""

    __tablename__ = "report_moderation_actions"

    __table_args__ = (
        CheckConstraint(
            "action IN ("
            "'review_update', "
            "'dismiss', "
            "'warning', "
            "'temporary_suspension', "
            "'permanent_deactivation', "
            "'close'"
            ")",
            name="ck_report_moderation_valid_action",
        ),
        CheckConstraint(
            "previous_status IN ("
            "'pending', "
            "'under_review', "
            "'resolved', "
            "'dismissed'"
            ")",
            name="ck_report_moderation_previous_status",
        ),
        CheckConstraint(
            "("
            "action = 'review_update' AND "
            "new_status IN ("
            "'pending', 'under_review', "
            "'resolved', 'dismissed'"
            ")"
            ") OR ("
            "action <> 'review_update' AND "
            "new_status IN ('resolved', 'dismissed')"
            ")",
            name="ck_report_moderation_new_status",
        ),
        CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_report_moderation_reason_required",
        ),
        CheckConstraint(
            "("
            "action = 'review_update' AND "
            "previous_is_active IS NULL AND "
            "new_is_active IS NULL AND "
            "previous_suspended_until IS NULL AND "
            "new_suspended_until IS NULL"
            ") OR ("
            "action <> 'review_update' AND "
            "previous_is_active IS NOT NULL AND "
            "new_is_active IS NOT NULL"
            ")",
            name="ck_report_moderation_account_state",
        ),
        Index(
            "ix_report_moderation_report_created",
            "report_id",
            "created_at",
        ),
        Index(
            "ix_report_moderation_user_created",
            "reported_user_id",
            "created_at",
        ),
        Index(
            "ix_report_moderation_admin_created",
            "admin_id",
            "created_at",
        ),
        Index(
            "ix_report_moderation_action_created",
            "action",
            "created_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    report_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "user_reports.id",
            name="fk_report_moderation_report",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    admin_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_report_moderation_admin",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    reported_user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey(
            "users.id",
            name="fk_report_moderation_reported_user",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )

    action: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    reason: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )

    previous_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    new_status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
    )

    previous_admin_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    new_admin_notes: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )

    previous_is_active: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )

    new_is_active: Mapped[bool | None] = mapped_column(
        Boolean,
        nullable=True,
    )

    previous_suspended_until: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    new_suspended_until: Mapped[
        datetime | None
    ] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
