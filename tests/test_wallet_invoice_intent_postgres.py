"""Synthetic PostgreSQL intent tests. No operational producer or consumer."""

import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import OutboxEvent, WalletInvoice, WalletInvoiceSequence
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import PromotionalOffer, UserPersonalizedOffer
from app.services.wallet_invoice_events import validate_invoice_event
from app.services.wallet_invoice_intent_service import (
    InvoiceIntentConflict, create_wallet_invoice_intent as create,
)
from test_user_management_migrations_postgres import migration_db  # noqa: F401
from test_wallet_invoice_models_postgres import sequence, user


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)


@pytest.fixture(scope="module")
def engine():
    source = os.getenv("CALLS_TEST_DATABASE_URL")
    if not source:
        pytest.skip("Requires migrated disposable PostgreSQL")
    url = sa.engine.make_url(source)
    if (url.get_backend_name() != "postgresql" or url.host != "127.0.0.1"
            or not (url.database or "").endswith("_test") or set(url.query) - {"sslmode"}):
        pytest.fail("Requires a local disposable PostgreSQL test database")
    engine = sa.create_engine(url)
    try:
        with engine.connect() as conn:
            assert conn.scalar(sa.text("SELECT current_database()")) == url.database
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def db(engine):
    with Session(engine, autoflush=False) as session:
        yield session
        session.rollback()


def paid_purchase(db, bonus=0, offer=False, **changes):
    owner = user(db)
    package = db.scalar(sa.text("SELECT id FROM coin_packages LIMIT 1"))
    now = datetime.now(timezone.utc)
    fields = dict(user_id=owner, package_id=package, purchase_reference=uuid4().hex,
                  payment_status="paid", payment_provider="razorpay", paid_at=now,
                  provider_order_id="order_" + uuid4().hex, provider_payment_id="pay_" + uuid4().hex,
                  currency="INR", amount=Decimal("49.25"), coin_amount=100,
                  bonus_coins=bonus, offer_bonus_coins=0, total_coins=100 + bonus)
    if offer:
        campaign = PromotionalOffer(
            title="Test", description="Test", offer_type="bonus", target_rule="low_balance",
            package_id=package, original_price=Decimal("100"), discounted_price=Decimal("49.25"),
            bonus_coins=20, discount_percentage=Decimal("50.75"),
        )
        db.add(campaign)
        db.flush()
        terms = UserPersonalizedOffer(
            user_id=owner, promotional_offer_id=campaign.id, package_id=package,
            target_rule="low_balance", offer_title="Test", offer_description="Test",
            package_name="Test", coin_amount=100, package_bonus_coins=bonus, bonus_coins=20,
            total_coins=120 + bonus, original_price=Decimal("100"), discounted_price=Decimal("49.25"),
            currency="INR", generated_at=now, expires_at=now + timedelta(days=1),
        )
        db.add(terms)
        db.flush()
        fields.update(personalized_offer_id=terms.id, original_amount=Decimal("100.00"),
                      offer_bonus_coins=20, total_coins=120 + bonus)
    purchase = CoinPurchase(**(fields | changes))
    db.add(purchase)
    db.flush()
    return purchase


def issue_event(db, invoice):
    return db.scalars(sa.select(OutboxEvent).filter_by(aggregate_id=invoice.id)).one()


def counts(db):
    return tuple(db.scalar(sa.select(sa.func.count()).select_from(model))
                 for model in (WalletInvoice, OutboxEvent, WalletInvoiceSequence))


def test_disabled(db, monkeypatch):
    purchase = paid_purchase(db)
    before = counts(db)
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", False)
    assert create(db, purchase) is None
    assert counts(db) == before


@pytest.mark.parametrize("bonus,offer", [(0, False), (5, False), (5, True)])
def test_intent(db, bonus, offer):
    purchase = paid_purchase(db, bonus, offer)
    before = counts(db)
    transaction = db.get_transaction()
    invoice = create(db, purchase)
    db.refresh(invoice)
    assert invoice.status == "pending"
    assert (invoice.purchase_id, invoice.user_id) == (purchase.id, purchase.user_id)
    assert (invoice.payment_provider, invoice.payment_reference, invoice.paid_at) == (
        "razorpay", purchase.provider_payment_id, purchase.paid_at)
    assert invoice.currency == "INR" and invoice.paid_amount == invoice.total_amount == Decimal("49.25")
    assert invoice.original_amount == (Decimal("100.00") if offer else None)
    extra = 20 if offer else 0
    assert (invoice.purchased_coins, invoice.package_bonus_coins, invoice.offer_bonus_coins,
            invoice.total_credited_coins) == (100, bonus, extra, 100 + bonus + extra)
    for field in ("sequence_id invoice_number issued_at taxable_amount total_tax seller_snapshot "
                  "buyer_snapshot place_of_supply_snapshot tax_snapshot line_items tax_components "
                  "template_version financial_policy_version").split():
        assert getattr(invoice, field) is None
    event = issue_event(db, invoice)
    assert validate_invoice_event(event_type=event.event_type, aggregate_id=event.aggregate_id,
                                  payload=event.payload, deduplication_key=event.deduplication_key) == invoice.id
    assert event.payload == {"invoice_id": str(invoice.id)}
    assert event.deduplication_key == f"wallet.invoice.issue:{invoice.id}"
    assert event.available_at.utcoffset() is not None and event.published_at is None
    assert event.attempts == event.delivery_failures == 0
    assert create(db, purchase) is invoice
    assert db.get_transaction() is transaction and transaction.is_active
    assert counts(db) == (before[0] + 1, before[1] + 1, before[2])
    db.rollback()
    assert counts(db) == before


@pytest.mark.parametrize("changes", [
    dict(payment_status="pending"), dict(payment_status="refunded"), dict(payment_status="failed"),
    dict(payment_provider=None), dict(provider_order_id=" "), dict(provider_payment_id=None),
    dict(paid_at=None), dict(currency="USD"),
])
def test_ineligible_persisted_purchase(db, changes):
    purchase = paid_purchase(db, **changes)
    before = counts(db)
    with pytest.raises(InvoiceIntentConflict):
        create(db, purchase)
    assert counts(db) == before


def test_bound_and_locked_read(db, engine):
    purchase = paid_purchase(db)
    with Session(engine) as other, other.begin(), pytest.raises(InvoiceIntentConflict):
        create(other, purchase)
    purchase.amount = Decimal("1.999")
    with pytest.raises(InvoiceIntentConflict):
        create(db, purchase)
    db.refresh(purchase)
    db.execute(sa.update(CoinPurchase).where(CoinPurchase.id == purchase.id)
               .values(payment_status="refunded").execution_options(synchronize_session=False))
    assert purchase.payment_status == "paid"
    with pytest.raises(InvoiceIntentConflict):
        create(db, purchase)
    db.expunge(purchase)
    with pytest.raises(InvoiceIntentConflict):
        create(db, purchase)


@pytest.mark.parametrize("status", ["pending", "failed", "review_required", "issued"])
def test_preserve_lifecycle(db, status):
    purchase = paid_purchase(db)
    invoice = create(db, purchase)
    event = issue_event(db, invoice)
    invoice.status = status
    if status == "issued":
        # A complete synthetic issued fixture, without running any issuance logic.
        invoice.sequence_id = sequence(db)
        invoice.invoice_number = "TEST"
        invoice.issued_at = invoice.paid_at
        invoice.taxable_amount, invoice.total_tax = invoice.paid_amount, Decimal("0")
        invoice.tax_components = []
        invoice.line_items = [{"test": True}]
        for field in ("seller_snapshot", "buyer_snapshot", "place_of_supply_snapshot", "tax_snapshot"):
            setattr(invoice, field, {"test": True})
        invoice.template_version = invoice.financial_policy_version = "test"
    event.attempts, event.delivery_failures = 4, 2
    event.available_at += timedelta(hours=1)
    event.published_at = invoice.paid_at if status == "issued" else None
    event.last_error = "test"
    db.flush()
    def snapshot(row):
        return tuple(getattr(row, column.name) for column in row.__table__.columns)
    before = snapshot(invoice), snapshot(event)
    assert create(db, purchase) is invoice
    db.refresh(invoice)
    db.refresh(event)
    assert before == (snapshot(invoice), snapshot(event))


@pytest.mark.parametrize("damage", [
    "invoice", "event", "payment_reference", "amount", "payload", "key", "aggregate", "kind", "duplicate",
])
def test_conflict_never_repairs(db, damage):
    purchase = paid_purchase(db)
    invoice = create(db, purchase)
    event = issue_event(db, invoice)
    if damage == "invoice":
        db.delete(invoice)
    elif damage == "event":
        db.delete(event)
    elif damage == "payment_reference":
        invoice.payment_reference = "pay_different"
    elif damage == "amount":
        invoice.total_amount = invoice.paid_amount = Decimal("49.24")
    elif damage == "payload":
        event.payload = {"invoice_id": str(uuid4())}
    elif damage == "key":
        event.deduplication_key = None
    elif damage == "aggregate":
        event.aggregate_id = uuid4()
    elif damage == "kind":
        event.event_type = "wallet.invoice.other"
    else:
        db.add(OutboxEvent(aggregate_id=invoice.id, event_type=event.event_type, payload=event.payload))
    db.flush()
    before = counts(db)
    with pytest.raises(InvoiceIntentConflict):
        create(db, purchase)
    assert not db.new and not db.dirty and counts(db) == before


def test_ownership(db):
    purchase = paid_purchase(db)
    invoice = create(db, purchase)
    with pytest.raises(sa.exc.IntegrityError) as error:
        with db.begin_nested():
            db.execute(sa.update(WalletInvoice).where(WalletInvoice.id == invoice.id).values(user_id=user(db)))
    assert error.value.orig.sqlstate == "23503"


def test_forced_event_failure_aborts_caller_transaction(db):
    before = counts(db)
    purchase = paid_purchase(db)
    identity = purchase.id

    def force_failure(mapper, connection, event):
        assert connection.scalar(sa.select(WalletInvoice.id).filter_by(purchase_id=identity))
        event.delivery_failures = -1

    sa.event.listen(OutboxEvent, "before_insert", force_failure)
    try:
        with pytest.raises(sa.exc.IntegrityError) as error:
            create(db, purchase)
    finally:
        sa.event.remove(OutboxEvent, "before_insert", force_failure)
    assert error.value.orig.diag.constraint_name == "ck_outbox_delivery_failures_nonnegative"
    assert not db.is_active
    with pytest.raises(sa.exc.PendingRollbackError):
        db.commit()
    db.rollback()
    assert db.get(CoinPurchase, identity) is None and counts(db) == before


def test_concurrent_creators(migration_db):
    engine, alembic = migration_db
    alembic("upgrade", "head")
    with Session(engine) as db, db.begin():
        identity = paid_purchase(db).id
    ready = Barrier(2, timeout=10)

    def attempt():
        with Session(engine) as db, db.begin():
            db.execute(sa.text("SET LOCAL lock_timeout = '10s'"))
            purchase = db.get(CoinPurchase, identity)
            ready.wait()
            return create(db, purchase).id

    with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(lambda _: attempt(), range(2)))
    assert a == b
    with Session(engine) as db, db.begin():
        assert counts(db) == (1, 1, 0)
        assert create(db, db.get(CoinPurchase, identity)).id == a
