"""Private archive metadata only. A ready document is permanent."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletInvoiceDocument(Base):
    __tablename__ = "wallet_invoice_documents"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["wallet_invoices.id"],
            name="fk_wallet_invoice_documents_invoice_id",
        ),
        sa.UniqueConstraint("invoice_id", name="uq_wallet_invoice_documents_invoice_id"),
        sa.UniqueConstraint("id", "invoice_id", name="uq_wallet_invoice_documents_id_invoice_id"),
        sa.UniqueConstraint("object_key", name="uq_wallet_invoice_documents_object_key"),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_wallet_invoice_documents_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND lease_token IS NOT "
            "NULL) OR (status <> 'processing' AND lease_expires_at IS NULL AND lease_token "
            "IS NULL)",
            name="ck_wallet_invoice_documents_lease",
        ),
        sa.CheckConstraint(
            "failure_code ~ '^[a-zA-Z0-9_-]+$'",
            name="ck_wallet_invoice_documents_failure",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'ready', 'failed')",
            name="ck_wallet_invoice_documents_status",
        ),
        sa.CheckConstraint(
            "object_key ~ '^[A-Za-z0-9_-][A-Za-z0-9._/-]*$' AND object_key !~ '(^|/)[.]{1,2}(/|$)|//|/$'",
            name="ck_wallet_invoice_documents_key",
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_wallet_invoice_documents_checksum",
        ),
        sa.CheckConstraint(
            "size_bytes BETWEEN 1 AND 5242880",
            name="ck_wallet_invoice_documents_size",
        ),
        sa.CheckConstraint(
            "status <> 'ready' OR (object_key IS NOT NULL AND sha256 IS NOT NULL AND size_bytes "
            "IS NOT NULL AND mime_type IS NOT NULL AND mime_type = 'application/pdf' AND template_version "
            "IS NOT NULL AND btrim(template_version) <> '' AND renderer_version IS NOT NULL "
            "AND btrim(renderer_version) <> '' AND generated_at IS NOT NULL AND next_retry_at "
            "IS NULL)",
            name="ck_wallet_invoice_documents_ready",
        ),
        sa.CheckConstraint(
            "next_retry_at IS NULL OR status = 'failed'",
            name="ck_wallet_invoice_documents_retry",
        ),
        sa.Index("ix_wallet_invoice_documents_status_next_retry_at", "status", "next_retry_at"),
        sa.Index("ix_wallet_invoice_documents_status_lease_expires_at", "status", "lease_expires_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), default=uuid.uuid4
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(sa.String(16), server_default="pending")
    object_key: Mapped[str | None] = mapped_column(sa.String(512))
    sha256: Mapped[str | None] = mapped_column(sa.String(64))
    size_bytes: Mapped[int | None] = mapped_column(sa.BigInteger())
    mime_type: Mapped[str | None] = mapped_column(sa.String(64))
    template_version: Mapped[str | None] = mapped_column(sa.String(64))
    renderer_version: Mapped[str | None] = mapped_column(sa.String(64))
    generated_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    attempt_count: Mapped[int] = mapped_column(sa.Integer(), server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    failure_code: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now()
    )
