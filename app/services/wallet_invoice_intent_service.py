"""Internal invoice intent for an already verified, newly settled purchase."""

from datetime import datetime
from uuid import UUID, uuid5

from sqlalchemy import and_, inspect, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.coin_purchase import CoinPurchase
from app.models.outbox_event import OutboxEvent
from app.models.wallet_invoice import WalletInvoice
from app.schemas.payment_evidence import check_identifier
from app.services.payment_reconciliation_service import exact_minor_units
from app.services.wallet_invoice_events import (
    WALLET_INVOICE_ISSUE_EVENT,
    invoice_issue_deduplication_key,
    validate_invoice_event,
)


# Stable across retries so an orphaned issue event is detectable even after
# deletion of a pending invoice. Invoice IDs are identifiers, never credentials.
_INVOICE_NAMESPACE = UUID("be757807-e5b4-4ea8-94aa-5b09a937132a")


class InvoiceIntentConflict(ValueError):
    """Settlement data or an existing intent requires investigation."""


def _snapshot(purchase: CoinPurchase) -> dict:
    if purchase.payment_status != "paid" or purchase.payment_provider != "razorpay":
        raise InvoiceIntentConflict("Ineligible purchase")
    if not isinstance(purchase.paid_at, datetime) or purchase.paid_at.utcoffset() is None:
        raise InvoiceIntentConflict("Missing or naive settlement timestamp")
    try:
        check_identifier(purchase.provider_order_id, "order")
        check_identifier(purchase.provider_payment_id, "pay")
        paid = exact_minor_units(purchase.amount, purchase.currency)
        original = purchase.original_amount
        original_units = None if original is None else exact_minor_units(original, purchase.currency)
    except ValueError as exc:
        raise InvoiceIntentConflict("Invalid settlement identity or amount") from exc

    coins = (purchase.coin_amount, purchase.bonus_coins, purchase.offer_bonus_coins)
    if (any(type(n) is not int or n < 0 for n in coins) or not purchase.coin_amount
            or type(purchase.total_coins) is not int or sum(coins) != purchase.total_coins):
        raise InvoiceIntentConflict("Invalid credited coin breakdown")
    if purchase.personalized_offer_id is None:
        if original is not None or purchase.offer_bonus_coins:
            raise InvoiceIntentConflict("Unexpected offer terms")
    elif original_units is None or original_units < paid:
        raise InvoiceIntentConflict("Invalid offer amount")

    return dict(
        purchase_id=purchase.id, user_id=purchase.user_id,
        payment_provider=purchase.payment_provider, payment_reference=purchase.provider_payment_id,
        paid_at=purchase.paid_at, currency=purchase.currency,
        purchased_coins=purchase.coin_amount, package_bonus_coins=purchase.bonus_coins,
        offer_bonus_coins=purchase.offer_bonus_coins, total_credited_coins=purchase.total_coins,
        original_amount=original, paid_amount=purchase.amount, total_amount=purchase.amount,
    )


def create_wallet_invoice_intent(db: Session, purchase: CoinPurchase) -> WalletInvoice | None:
    """Call only after verified new settlement and flush, before caller commit.

    A paid row does not authenticate a gateway payment. Never call from historical
    reads or paid replays. The caller must roll back on any exception.
    """
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return None
    if not db.in_transaction() or not db.is_active:
        raise InvoiceIntentConflict("Active caller transaction required")
    if not isinstance(purchase, CoinPurchase):
        raise InvoiceIntentConflict("Expected a persisted purchase")
    state = inspect(purchase)
    if (state.session is not db or not state.persistent or state.modified
            or purchase in db.deleted):
        raise InvoiceIntentConflict("Expected a flushed purchase in this session")
    if any(isinstance(row, (WalletInvoice, OutboxEvent))
           for rows in (db.new, db.dirty, db.deleted) for row in rows):
        raise InvoiceIntentConflict("Flush invoice and outbox changes before creating an intent")

    # Do not let autoflush promote unverified local edits before the locked read.
    with db.no_autoflush:
        locked = db.get(CoinPurchase, state.identity, populate_existing=True, with_for_update=True)
        if locked is None:
            raise InvoiceIntentConflict("Missing purchase")
        snapshot = _snapshot(locked)
        invoice_id = uuid5(_INVOICE_NAMESPACE, str(locked.id))
        invoice = db.scalar(
            select(WalletInvoice).where(WalletInvoice.purchase_id == locked.id)
            .execution_options(populate_existing=True).with_for_update()
        )
        if invoice is not None:
            if any(getattr(invoice, key) != value for key, value in snapshot.items()):
                raise InvoiceIntentConflict("Invoice does not match settlement")
            invoice_id = invoice.id

        key = invoice_issue_deduplication_key(invoice_id)
        events = db.scalars(
            select(OutboxEvent).where(or_(
                OutboxEvent.deduplication_key == key,
                and_(OutboxEvent.aggregate_id == invoice_id,
                     OutboxEvent.event_type == WALLET_INVOICE_ISSUE_EVENT),
            )).execution_options(populate_existing=True).with_for_update().limit(2)
        ).all()
        if invoice is not None:
            if len(events) != 1 or events[0].aggregate_id != invoice_id:
                raise InvoiceIntentConflict("Missing or conflicting issue event")
            event = events[0]
            try:
                validate_invoice_event(
                    event_type=event.event_type, aggregate_id=event.aggregate_id,
                    payload=event.payload, deduplication_key=event.deduplication_key,
                )
            except ValueError as exc:
                raise InvoiceIntentConflict("Invalid stored issue event") from exc
            return invoice
        if events:
            raise InvoiceIntentConflict("Issue event without invoice")

    fields = dict(event_type=WALLET_INVOICE_ISSUE_EVENT, aggregate_id=invoice_id,
                  payload={"invoice_id": str(invoice_id)}, deduplication_key=key)
    validate_invoice_event(**fields)
    invoice = WalletInvoice(id=invoice_id, status="pending", **snapshot)
    db.add(invoice)
    db.flush()
    db.add(OutboxEvent(**fields, attempts=0, delivery_failures=0))
    db.flush()
    return invoice
