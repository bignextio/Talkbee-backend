"""Temporary immutable PDF bytes for archive recovery."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletInvoicePDFStaging(Base):
    __tablename__ = "wallet_invoice_pdf_staging"

    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["wallet_invoice_documents.id"],
            name="fk_wallet_invoice_pdf_staging_document",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "size_bytes BETWEEN 1 AND 5242880",
            name="ck_wallet_invoice_pdf_staging_size",
        ),
        sa.CheckConstraint(
            "octet_length(content) = size_bytes",
            name="ck_wallet_invoice_pdf_staging_length",
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_wallet_invoice_pdf_staging_checksum",
        ),
        sa.CheckConstraint(
            "encode(digest(content, 'sha256'), 'hex') = sha256",
            name="ck_wallet_invoice_pdf_staging_digest",
        ),
        sa.CheckConstraint(
            "substring(content from 1 for 5) = "
            "decode('255044462d', 'hex')",
            name="ck_wallet_invoice_pdf_staging_header",
        ),
        sa.CheckConstraint(
            "btrim(template_version) <> '' AND "
            "btrim(renderer_version) <> ''",
            name="ck_wallet_invoice_pdf_staging_versions",
        ),
    )

    document_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
    )

    lease_token: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )

    content: Mapped[bytes] = mapped_column(
        sa.LargeBinary(),
        nullable=False,
        deferred=True,
    )

    sha256: Mapped[str] = mapped_column(
        sa.String(64),
        nullable=False,
    )

    size_bytes: Mapped[int] = mapped_column(
        sa.BigInteger(),
        nullable=False,
    )

    template_version: Mapped[str] = mapped_column(
        sa.String(64),
        nullable=False,
    )

    renderer_version: Mapped[str] = mapped_column(
        sa.String(64),
        nullable=False,
    )

    generated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=False,
    )
