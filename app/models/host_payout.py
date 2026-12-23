"""Host payout requests and their Cashfree Payouts transfer state.

Status flow:
    PENDING_APPROVAL -> PROCESSING (admin approved, transfer sent) -> PAID
    PENDING_APPROVAL -> REJECTED (admin) | CANCELLED (host)
    PROCESSING -> FAILED | REVERSED ; PAID -> REVERSED
PENDING_APPROVAL, PROCESSING and PAID payouts hold the host's balance;
the others return it.
"""

import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PAYOUT_STATUSES = ("PENDING_APPROVAL", "PROCESSING", "PAID", "FAILED", "REJECTED", "CANCELLED", "REVERSED")
OPEN_PAYOUT_STATUSES = ("PENDING_APPROVAL", "PROCESSING")
BALANCE_HOLDING_STATUSES = ("PENDING_APPROVAL", "PROCESSING", "PAID")


class HostPayout(Base):
    __tablename__ = "host_payouts"
    __table_args__ = (
        CheckConstraint("amount_paise > 0", name="ck_host_payouts_amount_positive"),
        CheckConstraint(
            "status IN ('PENDING_APPROVAL','PROCESSING','PAID','FAILED','REJECTED','CANCELLED','REVERSED')",
            name="ck_host_payouts_status",
        ),
        Index("ix_host_payouts_host_created", "host_id", "created_at"),
        Index("ix_host_payouts_status_created", "status", "created_at"),
        # One open payout per host at a time.
        Index(
            "uq_host_payouts_one_open_per_host",
            "host_id",
            unique=True,
            postgresql_where=text("status IN ('PENDING_APPROVAL','PROCESSING')"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()"))
    host_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("hosts.id", name="fk_host_payouts_host_id"), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id", name="fk_host_payouts_user_id"), nullable=False)
    # Our Cashfree transfer_id: alphanumeric, at most 40 characters.
    transfer_id: Mapped[str] = mapped_column(String(40), nullable=False, unique=True)
    amount_paise: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="INR", server_default=text("'INR'"))
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING_APPROVAL", server_default=text("'PENDING_APPROVAL'"))

    # Destination snapshot at request time: from a verified UPI ID, or the UPI
    # ID a Reverse Penny Drop bank verification was paid from.
    upi_verification_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("upi_verifications.id", name="fk_host_payouts_upi_verification_id", ondelete="SET NULL")
    )
    bank_verification_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("bank_verifications.id", name="fk_host_payouts_bank_verification_id", ondelete="SET NULL")
    )
    vpa: Mapped[str] = mapped_column(String(255), nullable=False)
    beneficiary_name: Mapped[str] = mapped_column(String(100), nullable=False)

    # Cashfree transfer state (codes only; no raw provider bodies).
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    cf_transfer_id: Mapped[str | None] = mapped_column(String(64))
    provider_status: Mapped[str | None] = mapped_column(String(40))
    provider_status_code: Mapped[str | None] = mapped_column(String(64))
    utr: Mapped[str | None] = mapped_column(String(64))
    failure_reason: Mapped[str | None] = mapped_column(String(100))

    # Admin review.
    reviewed_by_admin_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admin_users.id", name="fk_host_payouts_reviewed_by_admin_id")
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    rejection_reason: Mapped[str | None] = mapped_column(String(500))

    processing_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
