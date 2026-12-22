"""Financial snapshots. Unknown fields stay NULL until reviewed and issued."""

import uuid
from datetime import datetime
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class WalletInvoice(Base):
    __tablename__ = "wallet_invoices"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["purchase_id", "user_id"], ["coin_purchases.id", "coin_purchases.user_id"],
            name="fk_wallet_invoices_purchase_id_user_id",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name="fk_wallet_invoices_user_id",
        ),
        sa.ForeignKeyConstraint(
            ["sequence_id"], ["wallet_invoice_sequences.id"],
            name="fk_wallet_invoices_sequence_id",
        ),
        sa.UniqueConstraint("purchase_id", name="uq_wallet_invoices_purchase_id"),
        sa.UniqueConstraint("sequence_id", "invoice_number", name="uq_wallet_invoices_sequence_id_invoice_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'review_required', 'issued', 'failed')",
            name="ck_wallet_invoices_status",
        ),
        sa.CheckConstraint(
            "status = 'issued' OR (invoice_number IS NULL AND issued_at IS NULL)",
            name="ck_wallet_invoices_number",
        ),
        sa.CheckConstraint(
            "status <> 'issued' OR (sequence_id IS NOT NULL AND invoice_number IS NOT NULL "
            "AND issued_at IS NOT NULL AND payment_provider IS NOT NULL AND payment_reference "
            "IS NOT NULL AND paid_at IS NOT NULL AND currency IS NOT NULL AND purchased_coins "
            "IS NOT NULL AND package_bonus_coins IS NOT NULL AND offer_bonus_coins IS NOT "
            "NULL AND total_credited_coins IS NOT NULL AND paid_amount IS NOT NULL AND taxable_amount "
            "IS NOT NULL AND total_tax IS NOT NULL AND total_amount IS NOT NULL AND seller_snapshot "
            "IS NOT NULL AND buyer_snapshot IS NOT NULL AND place_of_supply_snapshot IS NOT "
            "NULL AND tax_snapshot IS NOT NULL AND line_items IS NOT NULL AND tax_components "
            "IS NOT NULL AND template_version IS NOT NULL AND financial_policy_version IS "
            "NOT NULL)",
            name="ck_wallet_invoices_issued",
        ),
        sa.CheckConstraint(
            "btrim(invoice_number) <> '' AND btrim(payment_provider) <> '' AND btrim(payment_reference) "
            "<> '' AND btrim(template_version) <> '' AND btrim(financial_policy_version) <> "
            "'' AND currency ~ '^[A-Z]{3}$'",
            name="ck_wallet_invoices_text",
        ),
        sa.CheckConstraint(
            "purchased_coins > 0 AND package_bonus_coins >= 0 AND offer_bonus_coins >= 0 AND "
            "total_credited_coins > 0 AND total_credited_coins = purchased_coins + package_bonus_coins "
            "+ offer_bonus_coins",
            name="ck_wallet_invoices_coins",
        ),
        sa.CheckConstraint(
            "original_amount >= 0 AND original_amount <> 'NaN' AND paid_amount >= 0 AND paid_amount "
            "<> 'NaN' AND taxable_amount >= 0 AND taxable_amount <> 'NaN' AND total_tax >= "
            "0 AND total_tax <> 'NaN' AND total_amount >= 0 AND total_amount <> 'NaN'",
            name="ck_wallet_invoices_money",
        ),
        sa.CheckConstraint(
            "original_amount >= paid_amount AND total_amount = paid_amount AND taxable_amount "
            "+ total_tax = total_amount AND (status <> 'issued' OR paid_amount > 0)",
            name="ck_wallet_invoices_balance",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(seller_snapshot) = 'object' AND seller_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_seller",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(buyer_snapshot) = 'object' AND buyer_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_buyer",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(place_of_supply_snapshot) = 'object' AND place_of_supply_snapshot "
            "<> '{}'::jsonb",
            name="ck_wallet_invoices_place_of_supply",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(tax_snapshot) = 'object' AND tax_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_tax",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(line_items) = 'array' AND jsonb_array_length(line_items) > 0 AND "
            "NOT jsonb_path_exists(line_items, '$[*] ? (@.type() != \"object\" || @ == null)')",
            name="ck_wallet_invoices_items",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(tax_components) = 'array' AND jsonb_array_length(tax_components) "
            "<= 16",
            name="ck_wallet_invoices_components",
        ),
        sa.Index("ix_wallet_invoices_user_id_created_at", "user_id", "created_at"),
        sa.Index("ix_wallet_invoices_status_created_at", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), default=uuid.uuid4
    )
    purchase_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    status: Mapped[str] = mapped_column(sa.String(24), server_default="pending")
    sequence_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    invoice_number: Mapped[str | None] = mapped_column(sa.String(255))
    issued_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    payment_provider: Mapped[str | None] = mapped_column(sa.String(64))
    payment_reference: Mapped[str | None] = mapped_column(sa.String(128))
    paid_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    currency: Mapped[str | None] = mapped_column(sa.String(3))
    purchased_coins: Mapped[int | None] = mapped_column(sa.BigInteger())
    package_bonus_coins: Mapped[int | None] = mapped_column(sa.BigInteger())
    offer_bonus_coins: Mapped[int | None] = mapped_column(sa.BigInteger())
    total_credited_coins: Mapped[int | None] = mapped_column(sa.BigInteger())
    original_amount: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 2))
    paid_amount: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 2))
    taxable_amount: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 2))
    total_tax: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 2))
    total_amount: Mapped[Decimal | None] = mapped_column(sa.Numeric(18, 2))
    seller_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    buyer_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    place_of_supply_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    tax_snapshot: Mapped[dict | None] = mapped_column(JSONB(none_as_null=True))
    line_items: Mapped[list[dict] | None] = mapped_column(JSONB(none_as_null=True))
    tax_components: Mapped[list[dict] | None] = mapped_column(JSONB(none_as_null=True))
    template_version: Mapped[str | None] = mapped_column(sa.String(64))
    financial_policy_version: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), server_default=sa.func.now(), onupdate=sa.func.now()
    )
