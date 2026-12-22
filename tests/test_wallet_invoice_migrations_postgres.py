"""Check the invoice revision against the previous head and legacy outbox rows."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.models import (
    OutboxEvent, WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery,
    WalletInvoiceSequence, WalletInvoicePDFStaging,
)
from test_user_management_migrations_postgres import migration_db  # noqa: F401


def test_upgrade_repeat_downgrade_and_legacy_outbox(migration_db):
    engine, alembic = migration_db
    parent = "61606e2aa79a"
    alembic("upgrade", parent)
    before = set(sa.inspect(engine).get_table_names())
    legacy = uuid4()
    with engine.begin() as db:
        db.execute(sa.text(
            "INSERT INTO outbox_events (id, aggregate_id, event_type, payload) "
            "VALUES (:id, :id, 'test.legacy', '{}')"
        ), {"id": legacy})

    alembic("upgrade", "head")
    alembic("upgrade", "head")
    assert "20261222_0002 (head)" in alembic("current")
    inspector = sa.inspect(engine)
    models = (WalletInvoice, WalletInvoiceSequence, WalletInvoiceDocument, WalletInvoiceEmailDelivery, WalletInvoicePDFStaging)
    invoice_tables = {m.__tablename__ for m in models}
    assert invoice_tables <= (set(inspector.get_table_names()) - before)
    with engine.begin() as db:
        for model in models:
            table = model.__table__
            assert db.scalar(sa.select(sa.func.count()).select_from(table)) == 0
            actual = {c["name"]: c for c in inspector.get_columns(table.name)}
            assert set(actual) == set(table.columns.keys())
            for col in table.columns:
                assert col.nullable == actual[col.name]["nullable"]
                assert col.type.compile(engine.dialect) == actual[col.name]["type"].compile(engine.dialect)
            indexes = {i["name"] for i in inspector.get_indexes(table.name)}
            assert {i.name for i in table.indexes} <= indexes
        assert db.execute(sa.select(OutboxEvent.id, OutboxEvent.deduplication_key)).one() == (legacy, None)
        stmt = sa.insert(OutboxEvent).values(event_type="test.legacy", aggregate_id=legacy, payload={})
        db.execute(stmt)
        keyed = stmt.values(deduplication_key="test:legacy")
        db.execute(keyed)
        with pytest.raises(sa.exc.IntegrityError) as exc:
            with db.begin_nested():
                db.execute(keyed)
        assert exc.value.orig.sqlstate == "23505"

    alembic("downgrade", parent)
    inspector = sa.inspect(engine)
    assert set(inspector.get_table_names()) == before
    assert "deduplication_key" not in {c["name"] for c in inspector.get_columns("outbox_events")}
    with engine.connect() as db:
        assert db.scalar(sa.text("SELECT count(*) FROM outbox_events")) == 3
        assert db.scalar(sa.text("SELECT payload FROM outbox_events WHERE id=:id"), {"id": legacy}) == {}
    alembic("upgrade", "head")
