"""Wallet transactions name the issued invoice of the purchase they came from."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.main import app
from app.services.coin_purchase_service import (
    purchase_id_from_idempotency_key,
    purchase_idempotency_key,
)

URL = "/api/v1/wallet/transactions"


def _entry(key, **fields):
    return SimpleNamespace(
        id=uuid4(), transaction_type=fields.get("type", "purchase"),
        amount_coins=100, promo_coins=0, description="Coin purchase",
        call_id=fields.get("call_id"), created_at=datetime.now(timezone.utc),
        idempotency_key=key,
    )


@pytest.fixture
def api():
    user = SimpleNamespace(id=uuid4(), is_active=True)
    db = MagicMock()
    db.scalar.return_value = 0
    originals = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user
    client = TestClient(app)
    try:
        yield SimpleNamespace(user=user, db=db, client=client)
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(originals)


def test_key_parser_matches_only_the_purchase_credit():
    purchase = SimpleNamespace(id=uuid4())
    assert purchase_id_from_idempotency_key(purchase_idempotency_key(purchase)) == purchase.id
    assert purchase_id_from_idempotency_key(f"coin-purchase-offer-bonus:{purchase.id}") is None
    assert purchase_id_from_idempotency_key("coin-purchase:not-a-uuid") is None
    assert purchase_id_from_idempotency_key(None) is None
    assert purchase_id_from_idempotency_key(f"call:{purchase.id}") is None


def test_purchase_credit_carries_its_issued_invoice(api):
    purchase_id, invoice_id = uuid4(), uuid4()
    purchase = _entry(f"coin-purchase:{purchase_id}")
    call = _entry(f"call:{uuid4()}", type="debit", call_id=uuid4())
    bonus = _entry(f"coin-purchase-offer-bonus:{purchase_id}", type="credit")
    api.db.scalar.return_value = 3
    api.db.scalars.return_value.all.return_value = [purchase, call, bonus]
    api.db.execute.return_value.all.return_value = [
        SimpleNamespace(purchase_id=purchase_id, id=invoice_id, invoice_number="EMO/2026-27/000123"),
    ]

    response = api.client.get(URL)

    assert response.status_code == 200
    items = {item["id"]: item for item in response.json()["data"]["items"]}
    assert items[str(purchase.id)]["invoice_id"] == str(invoice_id)
    assert items[str(purchase.id)]["invoice_number"] == "EMO/2026-27/000123"
    # One invoice, one row: the offer bonus and the call show none.
    for other in (call, bonus):
        assert items[str(other.id)]["invoice_id"] is None
        assert items[str(other.id)]["invoice_number"] is None
    # The whole page is looked up in one query.
    assert api.db.execute.call_count == 1


def test_invoice_lookup_is_scoped_to_the_user_and_issued_invoices(api):
    purchase_id = uuid4()
    api.db.scalars.return_value.all.return_value = [_entry(f"coin-purchase:{purchase_id}")]
    api.db.execute.return_value.all.return_value = []

    response = api.client.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["items"][0]["invoice_id"] is None
    statement = api.db.execute.call_args.args[0]
    sql = str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "wallet_invoices.user_id" in sql and str(api.user.id) in sql
    assert "wallet_invoices.status = 'issued'" in sql
    assert str(purchase_id) in sql


def test_pages_without_purchases_make_no_invoice_query(api):
    api.db.scalars.return_value.all.return_value = [
        _entry(f"call:{uuid4()}", type="debit", call_id=uuid4()),
    ]

    response = api.client.get(URL)

    assert response.status_code == 200
    assert response.json()["data"]["items"][0]["invoice_id"] is None
    api.db.execute.assert_not_called()


def test_invoice_fields_are_documented():
    schema = app.openapi()["components"]["schemas"]["WalletTransactionItem"]["properties"]
    assert "invoice_id" in schema and "invoice_number" in schema
