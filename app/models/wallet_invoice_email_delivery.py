"""Provider acceptance and recipient delivery are distinct. Unknown outcomes need reconciliation."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletInvoiceEmailDelivery(Base):
    __tablename__ = "wallet_invoice_email_deliveries"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["wallet_invoices.id"],
            name="fk_wallet_invoice_email_deliveries_invoice_id",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "invoice_id"], ["wallet_invoice_documents.id", "wallet_invoice_documents.invoice_id"],
            name="fk_wallet_invoice_email_deliveries_document_id_invoice_id",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_wallet_invoice_email_deliveries_idempotency_key"),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_wallet_invoice_email_deliveries_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND lease_token IS NOT "
            "NULL) OR (status <> 'processing' AND lease_expires_at IS NULL AND lease_token "
            "IS NULL)",
            name="ck_wallet_invoice_email_deliveries_lease",
        ),
        sa.CheckConstraint(
            "failure_code ~ '^[a-zA-Z0-9_-]+$'",
            name="ck_wallet_invoice_email_deliveries_failure",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'retry_scheduled', 'accepted', 'delivered', "
            "'failed', 'delivery_unknown')",
            name="ck_wallet_invoice_email_deliveries_status",
        ),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> '' AND recipient_email ~ '^[^[:space:]@]+@[^[:space:]@]+$'",
            name="ck_wallet_invoice_email_deliveries_identity",
        ),
        sa.CheckConstraint(
            "(status = 'retry_scheduled') = (next_retry_at IS NOT NULL)",
            name="ck_wallet_invoice_email_deliveries_retry",
        ),
        sa.CheckConstraint(
            "status NOT IN ('accepted', 'delivered') OR accepted_at IS NOT NULL",
            name="ck_wallet_invoice_email_deliveries_accepted",
        ),
        sa.CheckConstraint(
            "(status = 'delivered') = (delivered_at IS NOT NULL) AND delivered_at >= accepted_at",
            name="ck_wallet_invoice_email_deliveries_delivered",
        ),
        sa.Index("ix_wallet_invoice_email_deliveries_status_next_retry_at", "status", "next_retry_at"),
        sa.Index("ix_wallet_invoice_email_deliveries_status_lease_expires_at", "status", "lease_expires_at"),
        sa.Index("ix_wallet_invoice_email_deliveries_invoice_id", "invoice_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), default=uuid.uuid4
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    document_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    recipient_email: Mapped[str] = mapped_column(sa.String(320))
    idempotency_key: Mapped[str] = mapped_column(sa.String(255))
    status: Mapped[str] = mapped_column(sa.String(24), server_default="pending")
    provider_message_id: Mapped[str | None] = mapped_column(sa.String(255))
    attempt_count: Mapped[int] = mapped_column(sa.Integer(), server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    lease_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    failure_code: Mapped[str | None] = mapped_column(sa.String(64))
    accepted_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now()
    )
