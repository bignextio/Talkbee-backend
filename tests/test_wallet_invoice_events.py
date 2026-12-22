"""Contract and defense against misrouted claims, without database access."""

import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest

from app.services.wallet_invoice_events import (
    WALLET_INVOICE_EVENT_PREFIX,
    WALLET_INVOICE_ISSUE_EVENT,
    invoice_issue_deduplication_key,
    validate_invoice_event,
)
from app.workers import outbox_worker


INVOICE = UUID("abcdef01-1234-4abc-8123-0123456789ab")
KEY = f"wallet.invoice.issue:{INVOICE}"


def event():
    return dict(event_type="wallet.invoice.issue", aggregate_id=INVOICE,
                payload={"invoice_id": str(INVOICE)}, deduplication_key=KEY)


def test_issue_contract():
    assert WALLET_INVOICE_EVENT_PREFIX == "wallet.invoice."
    assert WALLET_INVOICE_ISSUE_EVENT == "wallet.invoice.issue"
    assert validate_invoice_event(**event()) == INVOICE


def test_stable_key():
    assert invoice_issue_deduplication_key(INVOICE) == KEY
    assert invoice_issue_deduplication_key(UUID(str(INVOICE))) == KEY
    assert invoice_issue_deduplication_key(uuid4()) != KEY


@pytest.mark.parametrize("value", [None, "", "invalid", str(INVOICE), 42])
def test_aggregate_requires_uuid(value):
    with pytest.raises(ValueError):
        invoice_issue_deduplication_key(value)
    with pytest.raises(ValueError):
        validate_invoice_event(**(event() | {"aggregate_id": value}))


@pytest.mark.parametrize("value", [
    None, INVOICE, "invalid", INVOICE.hex, str(INVOICE).upper(), " " + str(INVOICE),
    "{" + str(INVOICE) + "}", str(uuid4()),
])
def test_payload_requires_matching_canonical_uuid(value):
    with pytest.raises(ValueError):
        validate_invoice_event(**(event() | {"payload": {"invoice_id": value}}))


@pytest.mark.parametrize("change", [
    dict(event_type="wallet.invoice.future"), dict(event_type="wallet.invoice.issue.extra"),
    dict(event_type="call_cleanup"), dict(event_type=None), dict(aggregate_id=uuid4()),
    dict(deduplication_key=None), dict(deduplication_key=KEY.upper()),
    dict(deduplication_key=f"wallet.invoice.issue:{uuid4()}"),
    dict(payload=None), dict(payload=[]), dict(payload={}),
    dict(payload={"invoice_id": str(INVOICE), "email": "private-marker"}),
])
def test_invalid_contract(change):
    with pytest.raises(ValueError) as exc:
        validate_invoice_event(**(event() | change))
    assert "private-marker" not in str(exc.value)


@pytest.mark.parametrize("kind", ["wallet.invoice.issue", "wallet.invoice.future"])
def test_dispatch_never_publishes_or_marks_invoice(monkeypatch, kind, caplog):
    manager, redis, presence, mark = Mock(), AsyncMock(), AsyncMock(), Mock()
    manager.connect = AsyncMock(return_value=redis)
    manager.close = AsyncMock()
    payload = {"target_type": "user", "target_id": "private-marker", "host_id": "host"}
    claim = Mock(side_effect=[(uuid4(), kind, payload), asyncio.CancelledError()])
    monkeypatch.setattr(outbox_worker, "RedisConnectionManager", lambda: manager)
    monkeypatch.setattr(outbox_worker, "PresenceService", lambda _: presence)
    monkeypatch.setattr(outbox_worker, "_claim", claim)
    monkeypatch.setattr(outbox_worker, "_mark", mark)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(outbox_worker.run())
    redis.publish.assert_not_awaited()
    presence.publish_host_event.assert_not_awaited()
    mark.assert_not_called()
    manager.close.assert_awaited_once()
    assert "event_id" not in payload and "private-marker" not in caplog.text
