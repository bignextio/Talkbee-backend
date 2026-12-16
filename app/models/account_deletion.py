"""Account deletion: one-time codes, the deletion audit trail and the vault."""

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import INET, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

DELETION_SOURCES = ("web_otp", "in_app", "admin")


class AccountDeletionOtp(Base):
    """A hashed 6-digit code emailed to confirm a website deletion request.

    Neither the code nor anything that could recover it is stored: only an
    HMAC of the code, bound to the user and this row.
    """

    __tablename__ = "account_deletion_otps"
    __table_args__ = (
        CheckConstraint("attempts_left >= 0", name="ck_account_deletion_otps_attempts"),
        Index("ix_account_deletion_otps_user_created", "user_id", "created_at"),
        Index("ix_account_deletion_otps_email_hash", "email_hash"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", name="fk_account_deletion_otps_user_id"), nullable=True,
    )
    email_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    otp_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts_left: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Set when a newer code replaced this one or the account was deleted.
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ip: Mapped[str | None] = mapped_column(String(45).with_variant(INET(), "postgresql"), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AccountDeletionEvent(Base):
    """Security log of every completed deletion (kept for the retention period)."""

    __tablename__ = "account_deletion_events"
    __table_args__ = (
        CheckConstraint(
            "source IN ('web_otp', 'in_app', 'admin')", name="ck_account_deletion_events_source",
        ),
        Index("ix_account_deletion_events_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"),
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", name="fk_account_deletion_events_user_id"), nullable=False,
    )
    source: Mapped[str] = mapped_column(String(20), nullable=False)
    result: Mapped[str] = mapped_column(String(30), nullable=False)
    ip: Mapped[str | None] = mapped_column(String(45).with_variant(INET(), "postgresql"), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Coins forfeited, calls ended, host earnings awaiting finance review, ...
    details: Mapped[dict] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict, server_default=text("'{}'"),
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class DeletedAccountVault(Base):
    """Restricted copy of a deleted account's identifiers until purge.

    The users row no longer holds the email or Google ID, so they can sign
    up again; this table keeps them for legal and fraud requests. No API
    reads it. Grant database access to it only to an admin role.
    """

    __tablename__ = "deleted_accounts_vault"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", name="fk_deleted_accounts_vault_user_id"), primary_key=True,
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    google_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    account_created_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    deleted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
