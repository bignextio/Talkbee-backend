"""Bind mocked payment IDs to orders created by the test checkout."""

import httpx


def payment_for(order_id, payment_id, amount, currency="INR"):
    return dict(entity="payment", id=payment_id, order_id=order_id, amount=amount,
                currency=currency, captured=True, status="captured", amount_refunded=0,
                refund_status=None)


def mock_checkout(monkeypatch):
    payments = {}

    def get(url, **kwargs):
        return httpx.Response(200, json=payments[url.rsplit("/", 1)[1]])

    monkeypatch.setattr(httpx, "get", get)
    return payments
