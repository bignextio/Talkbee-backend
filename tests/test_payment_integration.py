"""Exercise the real wallet router and ORM with an isolated database and fake HTTP."""

import asyncio
import hashlib
import hmac
import json
import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.api.routes.wallet import router
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.dependencies import get_current_user
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import PersonalizedOfferEvent, PromotionalOffer, UserPersonalizedOffer
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from tests.payment_fakes import payment_for
from tests.test_coin_packages import api, pg_engine  # noqa: F401

PATH = "/api/v1/wallet/purchase/"
PAY = payment_for("order_A1", "pay_A1", 8000)


def purchase(user, package, **changes):
    fields = dict(id=uuid4(), user_id=user, package_id=package, purchase_reference=uuid4().hex,
                  coin_amount=100, bonus_coins=5, offer_bonus_coins=0, total_coins=105,
                  amount=Decimal("80"), currency="INR", payment_status="pending",
                  payment_provider="razorpay", provider_order_id="order_A1")
    return CoinPurchase(**(fields | changes))


@pytest.fixture
def memory():
    # Start a real outer transaction before the wallet creation savepoint.
    # Python 3.11's sqlite3 driver does not accept the Python 3.12
    # ``autocommit`` connect argument; SQLAlchemy's default transaction mode
    # provides the same behavior needed by this rollback-oriented fixture.
    engine = create_engine("sqlite://", poolclass=StaticPool,
                           connect_args={"check_same_thread": False})

    @event.listens_for(engine, "connect")
    def disable_driver_transactions(dbapi_connection, _):
        # Keep explicit transaction control consistent across Python 3.11 and
        # 3.12 sqlite3 drivers.
        dbapi_connection.isolation_level = None

    @event.listens_for(engine, "begin")
    def begin_explicit(connection):
        connection.exec_driver_sql("BEGIN")

    @event.listens_for(engine, "before_cursor_execute")
    def no_invoice_sql(conn, cursor, statement, parameters, context, executemany):
        assert "wallet_invoice" not in statement.lower()
        assert "outbox_events" not in statement.lower()

    try:
        Base.metadata.create_all(engine, tables=[m.__table__ for m in (
            CoinPurchase, Wallet, WalletTransaction, UserPersonalizedOffer, PersonalizedOfferEvent,
        )])
        with Session(engine) as db:
            app = FastAPI()
            app.include_router(router)
            user = SimpleNamespace(id=uuid4())
            app.dependency_overrides[get_current_user] = lambda: user
            app.dependency_overrides[get_db] = lambda: db
            yield TestClient(app), db, user, uuid4(), {}
    finally:
        engine.dispose()


@pytest.fixture(params=["memory"] + (["postgres"] if os.getenv("CALLS_TEST_DATABASE_URL") else []))
def backend(request):
    if request.param == "memory":
        yield request.getfixturevalue("memory")
        return
    client, db, user, _, packages, headers = request.getfixturevalue("api")
    tables = ("wallet_invoices", "wallet_invoice_sequences", "wallet_invoice_documents",
              "wallet_invoice_email_deliveries", "outbox_events")

    def counts():
        return {name: db.scalar(text(f"SELECT count(*) FROM {name}")) for name in tables}

    before = counts()
    assert not any(before.values())
    yield client, db, user, packages[0].id, headers
    assert counts() == before


@pytest.fixture
def checkout(backend, monkeypatch):
    client, db, user, package, headers = backend
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "fake")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "checkout")
    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "hook")
    row = purchase(user.id, package)
    c = SimpleNamespace(client=client, db=db, headers=headers, user=user.id, package=package,
                        id=row.id, calls=[], result=PAY.copy(), before_fetch=None)
    db.add(row)
    db.commit()

    def get(url, **kwargs):
        assert not db.in_transaction()
        with pytest.raises(RuntimeError):
            asyncio.get_running_loop()
        c.calls.append(url)
        if c.before_fetch:
            c.before_fetch()
        if isinstance(c.result, Exception):
            raise c.result
        if isinstance(c.result, httpx.Response):
            return c.result
        return httpx.Response(200, json=c.result)

    monkeypatch.setattr(httpx, "get", get)
    return c


def mobile(c, payment="pay_A1", order="order_A1", signature=None):
    signature = signature or hmac.new(b"checkout", f"{order}|{payment}".encode(), hashlib.sha256).hexdigest()
    return c.client.post(PATH + "verify", headers=c.headers, json=dict(
        purchase_id=str(c.id), razorpay_order_id=order, razorpay_payment_id=payment,
        razorpay_signature=signature,
    ))


def hook(c, event="payment.captured", entity=PAY, signature=None, **order):
    payload = {"payment": {"entity": entity}} if entity else {}
    if event == "order.paid":
        payload["order"] = {"entity": dict(
            entity="order", id="order_A1", amount=8000, currency="INR", status="paid",
            amount_paid=8000, amount_due=0,
        ) | order}
    body = json.dumps(dict(entity="event", event=event, payload=payload)).encode()
    signature = signature or hmac.new(b"hook", body, hashlib.sha256).hexdigest()
    return c.client.post(PATH + "razorpay-webhook", content=body,
                         headers={"X-Razorpay-Signature": signature})


def untouched(c):
    c.db.expire_all()
    row = c.db.get(CoinPurchase, c.id)
    assert row.payment_status == "pending" and row.provider_payment_id is None
    assert c.db.scalar(select(WalletTransaction).where(WalletTransaction.user_id == c.user)) is None
    assert c.db.scalar(select(Wallet).where(Wallet.user_id == c.user)) is None


@pytest.mark.parametrize("first", [mobile, hook, lambda c: hook(c, "order.paid")])
def test_cross_channel_replay(checkout, first):
    c = checkout
    assert first(c).status_code == 200
    assert hook(c).json() == {"status": "ok"}
    assert hook(c, "order.paid").status_code == 200
    data = mobile(c).json()["data"]
    assert data["payment_status"] == "paid"
    assert data["coins_credited"] == data["balance_coins"] == 105
    assert mobile(c, "pay_B2").status_code == 409
    assert len(c.calls) == 1
    assert c.db.get(CoinPurchase, c.id).provider_payment_id == "pay_A1"
    ledger = c.db.scalars(select(WalletTransaction).where(WalletTransaction.user_id == c.user)).all()
    assert [(r.idempotency_key, r.amount_coins) for r in ledger] == [(f"coin-purchase:{c.id}", 105)]


@pytest.mark.parametrize("send", [mobile, hook])
@pytest.mark.parametrize("result,status", [
    (dict(status="authorized", captured=False), 503),
    (dict(status="failed", captured=False), 409),
    (dict(amount=7999), 409), (dict(amount=8001), 409),
    (dict(currency="USD"), 409), (dict(order_id="order_B"), 409), (dict(id="pay_B"), 409),
    (dict(status="refunded", amount_refunded=8000, refund_status="full"), 409),
    (dict(amount_refunded=1, refund_status="partial"), 409),
    (httpx.ConnectError("sensitive"), 503), (httpx.ReadTimeout("sensitive"), 503),
    (httpx.Response(401), 503), (httpx.Response(429), 503), (httpx.Response(500), 503),
    (httpx.Response(200, content=b"sensitive"), 503),
])
def test_no_credit(checkout, send, result, status):
    c = checkout
    c.result = PAY | result if isinstance(result, dict) else result
    response = send(c)
    assert response.status_code == status and "sensitive" not in response.text
    assert len(c.calls) == 1
    untouched(c)


def test_preflight(checkout):
    c = checkout
    assert mobile(c, signature="wrong").status_code == 400
    assert mobile(c, order="order_B").status_code == 400
    assert hook(c, signature="wrong").status_code == 400
    assert hook(c, "payment.authorized").json() == {"status": "ignored"}
    assert hook(c, entity=None).status_code == 503
    assert hook(c, entity=PAY | dict(order_id="order_Unknown")).status_code == 503
    assert hook(c, "order.paid", amount=100).status_code == 400
    assert hook(c, "order.paid", id="order_B").status_code == 400
    original = c.id
    c.id = uuid4()
    assert mobile(c).status_code == 404
    c.id = original
    assert c.calls == []
    untouched(c)


def test_reused_id(checkout):
    c = checkout
    c.db.add(purchase(c.user, c.package, provider_order_id="order_B",
                      provider_payment_id="pay_A1", payment_status="paid"))
    c.db.commit()
    assert mobile(c).status_code == 409
    untouched(c)


def test_wrong_owner(backend, monkeypatch):
    from app.models import User

    client, db, _, package, headers = backend
    other = User(id=uuid4(), email=f"other-{uuid4().hex}@example.com")
    if db.get_bind().dialect.name == "postgresql":
        db.add(other)
        db.flush()
    row = purchase(other.id, package)
    c = SimpleNamespace(client=client, id=row.id, headers=headers)
    db.add(row)
    db.commit()
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "checkout")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("Unexpected fetch"))
    assert mobile(c).status_code == 404


def test_delayed_capture_retry(checkout):
    c = checkout
    c.result.update(status="authorized", captured=False)
    assert mobile(c).status_code == 503
    untouched(c)
    c.result = PAY.copy()
    assert hook(c).status_code == 200
    assert mobile(c).json()["data"]["balance_coins"] == 105
    assert len(c.calls) == 2


def test_legacy_paid(checkout):
    c = checkout
    c.db.execute(update(CoinPurchase).where(CoinPurchase.id == c.id).values(payment_status="paid"))
    c.db.commit()
    assert mobile(c).status_code == hook(c).status_code == 409
    assert not c.calls
    assert c.db.get(CoinPurchase, c.id).provider_payment_id is None
    assert c.db.scalar(select(WalletTransaction).where(WalletTransaction.user_id == c.user)) is None


def test_changed_during_fetch(checkout):
    c = checkout

    def mutate():
        c.db.execute(update(CoinPurchase).where(CoinPurchase.id == c.id).values(amount=Decimal("85")))
        c.db.commit()

    c.before_fetch = mutate
    assert mobile(c).status_code == 409
    untouched(c)


@pytest.mark.parametrize("constraint, status", [
    ("unknown", 503), ("uq_coin_purchases_provider_payment_id", 409),
])
def test_rollback_after_credit(checkout, monkeypatch, constraint, status):
    c = checkout

    def failure():
        error = Exception("sensitive")
        error.diag = SimpleNamespace(constraint_name=constraint)
        raise IntegrityError("test", {}, error)

    with monkeypatch.context() as patch:
        patch.setattr(c.db, "commit", failure)
        response = mobile(c)
        assert response.status_code == status and "sensitive" not in response.text
    untouched(c)
    assert mobile(c).status_code == 200


@pytest.mark.parametrize("change", [dict(currency="USD"), dict(payment_provider="other")])
def test_unsupported_purchase(checkout, change):
    c = checkout
    c.db.execute(update(CoinPurchase).where(CoinPurchase.id == c.id).values(**change))
    c.db.commit()
    c.result.update(change if "currency" in change else {})
    assert mobile(c).status_code == 409
    untouched(c)


def test_discount_and_bonus(backend, monkeypatch):
    client, db, user, package, headers = backend
    campaign_id = uuid4()
    if db.get_bind().dialect.name == "postgresql":
        db.add(PromotionalOffer(
            id=campaign_id, title="Offer", description="Bonus", offer_type="bonus",
            target_rule="low_balance", package_id=package, original_price=Decimal("100"),
            discounted_price=Decimal("80"), bonus_coins=20, discount_percentage=20,
        ))
        db.flush()
    now = datetime.now(timezone.utc)
    offer = UserPersonalizedOffer(
        id=uuid4(), user_id=user.id, promotional_offer_id=campaign_id, package_id=package,
        target_rule="low_balance", offer_title="Offer", offer_description="Bonus",
        package_name="Coins", coin_amount=100, package_bonus_coins=5, bonus_coins=20,
        total_coins=125, original_price=Decimal("100"), discounted_price=Decimal("80"),
        currency="INR", generated_at=now, expires_at=now + timedelta(days=1),
    )
    row = purchase(user.id, package, personalized_offer_id=offer.id, original_amount=Decimal("100"),
                   offer_bonus_coins=20, total_coins=125)
    c = SimpleNamespace(client=client, id=row.id, headers=headers)
    db.add(offer)
    db.flush()
    db.add(row)
    db.commit()
    monkeypatch.setattr(settings, "RAZORPAY_KEY_ID", "fake")
    monkeypatch.setattr(settings, "RAZORPAY_KEY_SECRET", "checkout")
    monkeypatch.setattr(httpx, "get", lambda *a, **k: httpx.Response(200, json=PAY))
    assert mobile(c).json()["data"]["balance_coins"] == 125
    assert mobile(c).status_code == 200
    assert offer.status == "converted" and offer.purchase_id == c.id
    assert sorted(db.scalars(select(WalletTransaction.amount_coins))) == [20, 105]
    db.expire_all()
    assert (row.payment_status, row.provider_payment_id, row.amount) == ("paid", "pay_A1", Decimal("80"))
    assert (row.coin_amount, row.bonus_coins, row.offer_bonus_coins) == (100, 5, 20)
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id)) == 125
    assert set(db.scalars(select(WalletTransaction.idempotency_key))) == {
        f"coin-purchase:{c.id}", f"coin-purchase-offer-bonus:{c.id}",
    }
    assert len(db.scalars(select(PersonalizedOfferEvent).where(
        PersonalizedOfferEvent.user_offer_id == offer.id,
        PersonalizedOfferEvent.event_type == "converted",
    )).all()) == 1


def test_payment_constraint_rollback(checkout):
    """Force a real duplicate after the pre-check and before the purchase UPDATE."""
    c = checkout
    rival = purchase(c.user, c.package, provider_order_id="order_B")
    rival_id = rival.id
    c.db.add(rival)
    c.db.commit()
    injected = []

    def claim_payment(session, context, instances):
        if any(isinstance(r, CoinPurchase) and r.payment_status == "paid" for r in session.dirty):
            connection = session.connection()
            assert connection.scalar(select(Wallet.balance_coins).where(Wallet.user_id == c.user)) == 105
            connection.execute(update(CoinPurchase).where(CoinPurchase.id == rival_id)
                               .values(provider_payment_id="pay_A1"))
            injected.append(True)

    event.listen(c.db, "before_flush", claim_payment)
    try:
        response = mobile(c)
    finally:
        event.remove(c.db, "before_flush", claim_payment)
    assert injected == [True]
    # SQLite lacks the PostgreSQL diagnostic constraint name.
    assert response.status_code == (409 if c.db.get_bind().dialect.name == "postgresql" else 503)
    untouched(c)
    assert c.db.get(CoinPurchase, rival_id).provider_payment_id is None
    assert mobile(c).status_code == 200
    if c.db.get_bind().dialect.name == "postgresql":
        for operation in ("UPDATE wallet_transactions SET description='changed'",
                          "DELETE FROM wallet_transactions"):
            with pytest.raises(IntegrityError) as failure:
                with c.db.begin_nested():
                    c.db.execute(text(operation + " WHERE user_id=:uid"), {"uid": c.user})
            assert failure.value.orig.diag.constraint_name == "ck_wallet_transactions_immutable"
