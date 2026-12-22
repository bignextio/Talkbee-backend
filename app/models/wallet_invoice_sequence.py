"""Row-lockable counter per issuer, series and period. No reset policy is implied."""

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletInvoiceSequence(Base):
    __tablename__ = "wallet_invoice_sequences"
    __table_args__ = (
        sa.UniqueConstraint("issuer_scope", "series", "period", name="uq_wallet_invoice_sequences_issuer_scope_series_period"),
        sa.CheckConstraint(
            "btrim(issuer_scope) <> '' AND btrim(series) <> '' AND btrim(period) <> ''",
            name="ck_wallet_invoice_sequences_scope",
        ),
        sa.CheckConstraint(
            "last_value >= 0",
            name="ck_wallet_invoice_sequences_value",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), default=uuid.uuid4
    )
    issuer_scope: Mapped[str] = mapped_column(sa.String(128))
    series: Mapped[str] = mapped_column(sa.String(128))
    period: Mapped[str] = mapped_column(sa.String(128))
    last_value: Mapped[int] = mapped_column(sa.BigInteger(), server_default="0")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now()
    )
