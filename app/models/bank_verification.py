"""Bank account verifications through Cashfree Reverse Penny Drop (RPD).

The host pays Rs 1 from their UPI app; Cashfree reports the paying bank
account and UPI ID and refunds the rupee. A row is created with the RPD
request and only ever updated from Cashfree, never from client input. A
SUCCESS with a UPI ID is the host's payout account.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, LargeBinary, String, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

# Documented values of GET /verification/remitter/status.
RPD_STATUSES = ("CREATED", "SUCCESS", "FAILURE", "EXPIRED")
RPD_REVERSAL_STATUSES = ("TRANSFER_INITIATED", "TRANSFER_SUCCESS", "PENDING", "FAILED")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class BankVerification(Base):
    __tablename__ = "bank_verifications"
    __table_args__ = (
        CheckConstraint(_in("status", RPD_STATUSES), name="ck_bank_verifications_status"),
        CheckConstraint(
            f"reversal_status IS NULL OR {_in('reversal_status', RPD_REVERSAL_STATUSES)}",
            name="ck_bank_verifications_reversal_status",
        ),
        CheckConstraint("verification_id ~ '^[A-Za-z0-9._-]{1,50}$'", name="ck_bank_verifications_verification_id"),
        CheckConstraint("ref_id IS NULL OR ref_id ~ '^[0-9]{1,20}$'", name="ck_bank_verifications_ref_id"),
        CheckConstraint(
            "(bank_account_encrypted IS NULL) = (masked_bank_account IS NULL)",
            name="ck_bank_verifications_account_pair",
        ),
        Index("ix_bank_verifications_user_created", "user_id", "created_at"),
        Index("ix_bank_verifications_status_created", "status", "created_at"),
        # One payable request per user at a time.
        Index("uq_bank_verifications_user_open", "user_id", unique=True,
              postgresql_where=text("status = 'CREATED'")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # Ours, sent when the RPD request is created.
    verification_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    # Cashfree's, returned when the RPD request is created.
    ref_id: Mapped[str | None] = mapped_column(String(20), unique=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'CREATED'"), default="CREATED")
    reversal_status: Mapped[str | None] = mapped_column(String(30))
    bank_account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    masked_bank_account: Mapped[str | None] = mapped_column(String(40))
    ifsc: Mapped[str | None] = mapped_column(String(11))
    upi: Mapped[str | None] = mapped_column(String(255))
    name_at_bank: Mapped[str | None] = mapped_column(String(200))
    account_type: Mapped[str | None] = mapped_column(String(30))
    utr: Mapped[str | None] = mapped_column(String(40))
    name_match_score: Mapped[str | None] = mapped_column(String(10))
    name_match_result: Mapped[str | None] = mapped_column(String(40))
    added_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    processed_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    penny_collected_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Payment links from the create call: upi_link, gpay, phonepe, paytm, bhim,
    # qr_code (base64 PNG), url. Valid until valid_until (10 minutes).
    payment_links: Mapped[dict | None] = mapped_column(JSONB)
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Code of the last failed status check (provider or unexpected response).
    error_code: Mapped[str | None] = mapped_column(String(64))
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    provider: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'cashfree'"), default="cashfree")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
