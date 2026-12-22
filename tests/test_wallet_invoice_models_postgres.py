"""Exercise PostgreSQL enforcement directly, including changes bypassing ORM events."""

from decimal import Decimal
from uuid import uuid4

import pytest
import sqlalchemy as sa

from app.models import (
    WalletInvoice as Invoice,
    WalletInvoiceDocument as Document,
    WalletInvoiceEmailDelivery as Delivery,
    WalletInvoiceSequence as Sequence,
)
from app.models.coin_purchase import CoinPurchase
from test_user_management_migrations_postgres import migration_db  # noqa: F401


@pytest.fixture
def db(migration_db):
    engine, alembic = migration_db
    alembic("upgrade", "head")
    with engine.begin() as connection:
        yield connection


def reject(db, stmt, code="23514"):
    with pytest.raises(sa.exc.IntegrityError) as exc:
        with db.begin_nested():
            db.execute(stmt)
    assert exc.value.orig.sqlstate == code


def user(db):
    return db.scalar(sa.text("INSERT INTO users (email) VALUES (:email) RETURNING id"),
                     {"email": f"{uuid4()}@example.test"})


def purchase(db, owner):
    return db.scalar(sa.insert(CoinPurchase).values(
        user_id=owner, package_id=db.scalar(sa.text("SELECT id FROM coin_packages LIMIT 1")),
        purchase_reference=str(uuid4()), payment_status="paid", coin_amount=10,
        bonus_coins=2, total_coins=12, amount=Decimal("11.50"), currency="USD",
        payment_provider="test", provider_payment_id=str(uuid4()), paid_at=sa.func.now(),
    ).returning(CoinPurchase.id))


def sequence(db):
    return db.scalar(sa.insert(Sequence).values(
        issuer_scope="test", series="sample", period="period"
    ).returning(Sequence.id))


def issue(db, owner, scope):
    purchase_id = purchase(db, owner)
    reference = db.scalar(sa.select(CoinPurchase.provider_payment_id).where(CoinPurchase.id == purchase_id))
    return dict(
        purchase_id=purchase_id, user_id=owner, status="issued", invoice_number="sample",
        sequence_id=scope, issued_at=sa.func.now(), paid_at=sa.func.now(),
        payment_reference=reference, payment_provider="test", currency="USD",
        purchased_coins=10, package_bonus_coins=2, offer_bonus_coins=0, total_credited_coins=12,
        paid_amount=Decimal("11.50"), taxable_amount=Decimal("10.00"),
        total_tax=Decimal("1.50"), total_amount=Decimal("11.50"),
        tax_components=[{"name": "sample", "amount": "1.50"}],
        seller_snapshot={"legal_name": "Test"}, buyer_snapshot={"name": "Buyer"},
        place_of_supply_snapshot={"code": "XX"}, line_items=[{"quantity": 1}],
        tax_snapshot={"reverse_charge": False}, template_version="v1", financial_policy_version="test",
    )


def test_pending_review_and_purchase_owner(db):
    owner = user(db)
    stmt = sa.insert(Invoice).values(purchase_id=purchase(db, owner), user_id=owner)
    reject(db, stmt.values(user_id=user(db)), "23503")
    reject(db, stmt.values(status="invalid"))
    reject(db, stmt.values(status="issued"))
    record = db.execute(stmt.returning(Invoice.__table__)).one()
    assert record.status == "pending" and record.invoice_number is None
    reject(db, stmt, "23505")
    db.execute(sa.update(Invoice).values(status="review_required"))
    assert db.execute(sa.select(Invoice.status, Invoice.total_tax, Invoice.tax_snapshot)).one() == (
        "review_required", None, None
    )


def test_scope_financial_consistency_and_permanence(db):
    owner, scope = user(db), sequence(db)
    assert db.scalar(sa.select(Sequence.last_value).with_for_update()) == 0
    reject(db, sa.insert(Sequence).values(issuer_scope="test", series="sample", period="period"), "23505")
    reject(db, sa.update(Sequence).values(last_value=-1))
    db.execute(sa.update(Sequence).values(last_value=1))
    reject(db, sa.update(Sequence).values(last_value=0))
    reject(db, sa.update(Sequence).values(period="other"))
    stmt = sa.insert(Invoice).values(**issue(db, owner, scope))
    for change in [
        dict(paid_amount=-1), dict(original_amount=-1), dict(offer_bonus_coins=-1),
        dict(total_credited_coins=13), dict(taxable_amount=9), dict(total_amount=12),
        dict(tax_components=[]), dict(tax_components=[{"name": "sample", "amount": -1}]),
        dict(invoice_number=None), dict(seller_snapshot={}), dict(buyer_snapshot=None),
        dict(line_items=[]), dict(line_items=[{}]), dict(tax_snapshot=[]),
        dict(sequence_id=None), dict(financial_policy_version=None),
    ]:
        reject(db, stmt.values(**change))
    db.execute(stmt)
    second = sa.insert(Invoice).values(**issue(db, owner, scope))
    reject(db, second, "23505")
    other = db.scalar(sa.insert(Sequence).values(
        issuer_scope="other", series="sample", period="period"
    ).returning(Sequence.id))
    db.execute(second.values(sequence_id=other))
    for change in [dict(buyer_snapshot={"name": "Changed"}), dict(status="pending", invoice_number=None,
                   issued_at=None), dict(status="failed", invoice_number=None, issued_at=None)]:
        reject(db, sa.update(Invoice).values(**change))
    reject(db, sa.delete(Invoice))
    db.execute(sa.text("UPDATE users SET is_active=false, deleted_at=now() WHERE id=:id"), {"id": owner})
    assert db.scalar(sa.select(sa.func.count()).select_from(Invoice)) == 2


def test_private_pdf_and_delivery_lifecycles(db):
    owner, scope = user(db), sequence(db)
    invoice = db.scalar(sa.insert(Invoice).values(**issue(db, owner, scope)).returning(Invoice.id))
    other = db.scalar(sa.insert(Invoice).values(
        purchase_id=purchase(db, owner), user_id=owner
    ).returning(Invoice.id))
    doc = sa.insert(Document).values(invoice_id=invoice)
    for change in [
        dict(status="invalid"), dict(status="ready"), dict(attempt_count=-1),
        dict(status="processing"), dict(sha256="bad"), dict(size_bytes=0),
        dict(size_bytes=5242881), dict(object_key="/tmp/file"), dict(object_key="../file"),
        dict(object_key="https://example.test/file"), dict(object_key="C:\\file"),
        dict(failure_code="secret details"),
    ]:
        reject(db, doc.values(**change))
    doc_id = db.scalar(doc.returning(Document.id))
    reject(db, doc, "23505")
    send = sa.insert(Delivery).values(invoice_id=invoice, document_id=doc_id,
                                     idempotency_key="test", recipient_email="a@example.test")
    reject(db, send)
    update = sa.update(Document).where(Document.id == doc_id)
    db.execute(update.values(status="processing", lease_token=uuid4(), lease_expires_at=sa.func.now()))
    ready = update.values(status="ready", object_key="private/sample.pdf", sha256="a"*64,
                          size_bytes=5242880, mime_type="application/pdf", template_version="v1",
                          renderer_version="test", generated_at=sa.func.now(),
                          lease_token=None, lease_expires_at=None)
    reject(db, ready.values(mime_type="text/plain"))
    reject(db, ready.values(sha256=None))
    db.execute(ready)
    reject(db, update.values(status="pending"))
    reject(db, update.values(sha256="b"*64))
    reject(db, update.values(object_key="other.pdf"))
    reject(db, sa.delete(Document))
    reject(db, send.values(invoice_id=other), "23503")
    for change in [
        dict(status="invalid"), dict(attempt_count=-1), dict(status="accepted"),
        dict(status="delivered", accepted_at=sa.func.now()), dict(status="retry_scheduled"),
        dict(status="delivery_unknown", next_retry_at=sa.func.now()),
    ]:
        reject(db, send.values(**change))
    db.execute(send)
    reject(db, send, "23505")
    change = sa.update(Delivery)
    db.execute(change.values(status="retry_scheduled", next_retry_at=sa.func.now()))
    db.execute(change.values(status="delivery_unknown", next_retry_at=None))
    reject(db, change.values(status="retry_scheduled", next_retry_at=sa.func.now()))
    db.execute(change.values(status="accepted", accepted_at=sa.func.now()))
    assert db.scalar(sa.select(Delivery.delivered_at)) is None
    db.execute(change.values(status="delivered", delivered_at=sa.func.now()))
