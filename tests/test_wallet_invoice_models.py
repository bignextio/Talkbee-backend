"""Offline checks for invoice metadata. No application engine connection is needed."""

from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.database import Base
from app.models import (
    OutboxEvent, WalletInvoice, WalletInvoiceDocument,
    WalletInvoiceEmailDelivery, WalletInvoiceSequence,
)


def test_registered_tables_and_non_cascading_references():
    for model in (WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery, WalletInvoiceSequence):
        table = Base.metadata.tables[model.__tablename__]
        assert table is model.__table__
        assert isinstance(table.c.id.type, UUID)
        assert table.c.id.primary_key
        for column in table.columns:
            if isinstance(column.type, sa.DateTime):
                assert column.type.timezone
        for fk in table.foreign_keys:
            assert fk.column is not None
            assert fk.ondelete in (None, "RESTRICT", "NO ACTION")
    assert OutboxEvent.__table__.c.deduplication_key.nullable


def test_exact_money_and_nullable_draft_fields():
    columns = WalletInvoice.__table__.c
    for name in ("original_amount", "paid_amount", "taxable_amount", "total_tax", "total_amount"):
        column = columns[name]
        assert isinstance(column.type, sa.Numeric)
        assert column.type.python_type is Decimal
        assert column.type.scale == 2
        assert column.nullable and column.server_default is None
    for name in ("buyer_snapshot", "seller_snapshot", "place_of_supply_snapshot",
                 "tax_snapshot", "line_items", "tax_components"):
        column = columns[name]
        assert isinstance(column.type, JSONB)
        assert column.type.none_as_null
        assert column.nullable and column.server_default is None
