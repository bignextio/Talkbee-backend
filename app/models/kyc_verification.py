"""PAN and UPI verification records (Cashfree Secure ID)."""

import uuid
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

PAN_STATUSES = ("PENDING", "VERIFIED", "INVALID", "FAILED", "EXPIRED", "CANCELLED")
UPI_STATUSES = ("PENDING", "VALID", "INVALID", "ACCOUNT_BLOCKED", "FAILED", "EXPIRED")
PAN_METHODS = ("DIRECT", "DIGILOCKER")
NAME_MATCH_RESULTS = ("EXACT_MATCH", "MATCH", "PARTIAL_MATCH", "NO_MATCH", "UNAVAILABLE")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class PanVerification(Base):
    __tablename__ = "pan_verifications"
    __table_args__ = (
        CheckConstraint(_in("verification_status", PAN_STATUSES), name="ck_pan_verifications_status"),
        CheckConstraint(_in("verification_method", PAN_METHODS), name="ck_pan_verifications_method"),
        CheckConstraint(
            f"name_match_result IS NULL OR {_in('name_match_result', NAME_MATCH_RESULTS)}",
            name="ck_pan_verifications_name_match_result",
        ),
        CheckConstraint("consent_given", name="ck_pan_verifications_consent"),
        CheckConstraint(
            "(pan_encrypted IS NULL) = (pan_hash IS NULL)",
            name="ck_pan_verifications_pan_pair",
        ),
        Index("ix_pan_verifications_user_created", "user_id", "created_at"),
        Index("ix_pan_verifications_pan_hash", "pan_hash"),
        # One paid direct lookup in flight per user.
        Index(
            "uq_pan_verifications_user_pending_direct",
            "user_id",
            unique=True,
            postgresql_where=text("verification_status = 'PENDING' AND verification_method = 'DIRECT'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    verification_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    verification_method: Mapped[str] = mapped_column(String(20), nullable=False)
    verification_status: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_status: Mapped[str | None] = mapped_column(String(40))
    customer_name: Mapped[str | None] = mapped_column(String(100))
    pan_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    pan_hash: Mapped[str | None] = mapped_column(String(64))
    masked_pan: Mapped[str | None] = mapped_column(String(10))
    registered_name: Mapped[str | None] = mapped_column(String(200))
    category: Mapped[str | None] = mapped_column(String(40))
    aadhaar_linked: Mapped[bool | None] = mapped_column(Boolean)
    name_match_score: Mapped[int | None] = mapped_column(Integer)
    name_match_result: Mapped[str | None] = mapped_column(String(20))
    provider_name_match_score: Mapped[str | None] = mapped_column(String(10))
    provider_name_match_result: Mapped[str | None] = mapped_column(String(40))
    reference_id: Mapped[int | None] = mapped_column(BigInteger)
    authorization_url: Mapped[str | None] = mapped_column(Text)
    provider_response: Mapped[dict | None] = mapped_column(JSONB)
    provider: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'cashfree'"), default="cashfree")
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    consent_given: Mapped[bool] = mapped_column(Boolean, nullable=False)
    consent_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(255))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class UpiVerification(Base):
    __tablename__ = "upi_verifications"
    __table_args__ = (
        CheckConstraint(_in("verification_status", UPI_STATUSES), name="ck_upi_verifications_status"),
        CheckConstraint(
            f"name_match_result IS NULL OR {_in('name_match_result', NAME_MATCH_RESULTS)}",
            name="ck_upi_verifications_name_match_result",
        ),
        CheckConstraint("consent_given", name="ck_upi_verifications_consent"),
        Index("ix_upi_verifications_user_created", "user_id", "created_at"),
        Index("ix_upi_verifications_user_vpa", "user_id", "vpa"),
        Index(
            "uq_upi_verifications_user_pending",
            "user_id",
            unique=True,
            postgresql_where=text("verification_status = 'PENDING'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    verification_id: Mapped[str] = mapped_column(String(50), nullable=False, unique=True)
    merchant_user_id: Mapped[str] = mapped_column(String(100), nullable=False)
    vpa: Mapped[str] = mapped_column(String(255), nullable=False)
    customer_name: Mapped[str] = mapped_column(String(100), nullable=False)
    name_at_bank: Mapped[str | None] = mapped_column(String(200))
    verification_status: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_status: Mapped[str | None] = mapped_column(String(40))
    name_match_score: Mapped[int | None] = mapped_column(Integer)
    name_match_result: Mapped[str | None] = mapped_column(String(20))
    provider_name_match_score: Mapped[str | None] = mapped_column(String(10))
    provider_name_match_result: Mapped[str | None] = mapped_column(String(40))
    ifsc: Mapped[str | None] = mapped_column(String(11))
    bank_account_encrypted: Mapped[bytes | None] = mapped_column(LargeBinary)
    masked_bank_account: Mapped[str | None] = mapped_column(String(40))
    bank_name: Mapped[str | None] = mapped_column(String(120))
    bank_branch: Mapped[str | None] = mapped_column(String(120))
    bank_city: Mapped[str | None] = mapped_column(String(80))
    bank_state: Mapped[str | None] = mapped_column(String(80))
    utr: Mapped[str | None] = mapped_column(String(40))
    reference_id: Mapped[int | None] = mapped_column(BigInteger)
    provider_response: Mapped[dict | None] = mapped_column(JSONB)
    provider: Mapped[str] = mapped_column(String(20), nullable=False, server_default=text("'cashfree'"), default="cashfree")
    environment: Mapped[str] = mapped_column(String(20), nullable=False)
    consent_given: Mapped[bool] = mapped_column(Boolean, nullable=False)
    consent_timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consent_purpose: Mapped[str] = mapped_column(String(100), nullable=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(String(255))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PanDocument(Base):
    """The DigiLocker-issued PAN PDF of a verified host, encrypted at rest.

    One per verification. Removed when the account deletion is finalized.
    Only admins with kyc_documents.read can download it.
    """

    __tablename__ = "pan_documents"
    __table_args__ = (
        CheckConstraint("size_bytes > 0", name="ck_pan_documents_size"),
        Index("ix_pan_documents_user_created", "user_id", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    pan_verification_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("pan_verifications.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    content_type: Mapped[str] = mapped_column(String(50), nullable=False, default="application/pdf")
    content_encrypted: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
