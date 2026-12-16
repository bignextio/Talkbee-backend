
"""User model for Google-authenticated TalkBee users."""

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import JSON, Boolean, CheckConstraint, DateTime, Index, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from app.core.database import Base

if TYPE_CHECKING:
    from app.models.call import Call
    from app.models.host import Host


class User(Base):
    """A TalkBee user linked to a Google account."""

    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "role IN ('user', 'admin')",
            name="ck_users_valid_role",
        ),
        CheckConstraint(
            "deletion_source IS NULL OR deletion_source IN ('web_otp', 'in_app', 'admin')",
            name="ck_users_deletion_source",
        ),
        CheckConstraint(
            "deleted_at IS NULL OR (is_active = false AND purge_after IS NOT NULL)",
            name="ck_users_deleted_inactive",
        ),
        Index(
            "ix_users_purge_due", "purge_after",
            postgresql_where=text("deleted_at IS NOT NULL AND purged_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )

    google_id: Mapped[str | None] = mapped_column(
        String(255),
        unique=True,
        nullable=True,
    )

    password_hash: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    email: Mapped[str] = mapped_column(
        String(255),
        unique=True,
        nullable=False,
    )

    name: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )

    profile_picture: Mapped[str | None] = mapped_column(
        String(1000),
        nullable=True,
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="true",
    )

    # BIGNEXT-35: Administrator authorization
    role: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="user",
        server_default="user",
    )

    # BIGNEXT-35: Temporary account suspension
    suspended_until: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    # BIGNEXT-40: Multi-language support
    referral_claim_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True,
    )

    preferred_language: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        default="en",
        server_default="en",
    )

    # Languages the user speaks (multi-select), distinct from preferred_language.
    languages: Mapped[list[str]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"),
        nullable=False,
        default=list,
        server_default=text("'[]'"),
    )

    # Account deletion: the account is deactivated and hidden at deleted_at,
    # and anonymised by the purge job after purge_after (unless legal_hold).
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deletion_source: Mapped[str | None] = mapped_column(String(20), nullable=True)
    purge_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    purged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    legal_hold: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # HMAC of the email the account had; flags returning banned users.
    deleted_email_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Whether the account was deactivated or suspended when it was deleted.
    restricted_at_deletion: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false",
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

    host: Mapped["Host | None"] = relationship(
        "Host",
        back_populates="user",
        uselist=False,
    )

    initiated_calls: Mapped[list["Call"]] = relationship(
        "Call",
        foreign_keys="Call.caller_id",
        back_populates="caller",
    )

    @validates("email")
    def normalize_email(self, _key: str, value: str) -> str:
        """Normalize email addresses before storing them."""
        return value.strip().casefold()
