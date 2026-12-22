"""Settle paid coin purchases into the wallet ledger exactly once."""

import logging

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.coin_purchase import CoinPurchase
from app.models.wallet import Wallet
from app.services import razorpay_payment_service
from app.services.payment_reconciliation_service import Outcome, reconcile
from app.services.purchase_revalidation import PurchaseTerms, SettlementConflict, lock_and_revalidate
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SettledPurchase:
    purchase: PurchaseTerms
    coins_credited: int
    balance_coins: int


PURCHASE_IDEMPOTENCY_PREFIX = "coin-purchase:"


def purchase_idempotency_key(purchase: CoinPurchase) -> str:
    return f"{PURCHASE_IDEMPOTENCY_PREFIX}{purchase.id}"


def purchase_id_from_idempotency_key(key: object) -> UUID | None:
    """The purchase a wallet credit came from, or None for any other entry.

    Only the purchase credit itself matches; the separate offer-bonus credit
    (``coin-purchase-offer-bonus:``) does not, so one purchase maps to one row.
    """
    if not isinstance(key, str) or not key.startswith(PURCHASE_IDEMPOTENCY_PREFIX):
        return None
    try:
        return UUID(key[len(PURCHASE_IDEMPOTENCY_PREFIX):])
    except ValueError:
        return None


def offer_bonus_idempotency_key(purchase: CoinPurchase) -> str:
    return f"coin-purchase-offer-bonus:{purchase.id}"


class CapturePending(RuntimeError):
    """Retry verification of the same purchase later."""


def settle_paid_purchase(
    db: Session,
    terms: PurchaseTerms,
    payment_id: str,
) -> SettledPurchase:
    """Fetch before locking. The caller owns commit and rollback."""
    # Imported here: the offer service imports purchase models at load time.
    from app.services.personalized_offer_service import PersonalizedOfferService

    if db.in_transaction():
        raise RuntimeError("Release purchase read transaction before verification")
    if terms.payment.payment_status == "paid":
        # An authenticated replay may read a receipt but must never reach credit logic.
        if (terms.payment.payment_provider != "razorpay" or not terms.payment.provider_order_id
                or terms.payment.provider_payment_id != payment_id or not payment_id
                or terms.payment.currency != "INR"):
            raise SettlementConflict("Unverified settled identity")
        purchase = db.scalar(
            select(CoinPurchase).where(CoinPurchase.id == terms.purchase_id)
            .execution_options(populate_existing=True).with_for_update()
        )
        if purchase is None or PurchaseTerms.from_purchase(purchase) != terms:
            raise SettlementConflict("Changed settled purchase")
    else:
        evidence = razorpay_payment_service.fetch_payment(payment_id)
        if evidence.data.source != "fetch":
            raise SettlementConflict("Fresh provider response required")
        if reconcile(terms.payment, evidence, expected_payment_id=payment_id) == Outcome.NOT_CAPTURED:
            raise CapturePending()
        purchase = lock_and_revalidate(db, terms, evidence, payment_id)
    if purchase.payment_status == "paid":
        wallet = db.scalar(select(Wallet).where(Wallet.user_id == purchase.user_id))
        if wallet is None:
            raise SettlementConflict("Missing settled wallet")
        return SettledPurchase(PurchaseTerms.from_purchase(purchase), purchase.total_coins, wallet.balance_coins)

    wallet = get_or_create_wallet(db, purchase.user_id)
    # Re-read under the row lock so a concurrent call debit can't be lost.
    db.refresh(wallet, with_for_update=True)

    if purchase.payment_status != "pending":
        raise ValueError(f"Cannot settle a {purchase.payment_status} purchase")

    package_coins = purchase.total_coins - purchase.offer_bonus_coins
    record_locked_wallet_change(
        db,
        wallet,
        package_coins,
        "purchase",
        purchase_idempotency_key(purchase),
        description=f"Coin purchase: {package_coins} coins",
    )
    if purchase.offer_bonus_coins > 0:
        record_locked_wallet_change(
            db,
            wallet,
            purchase.offer_bonus_coins,
            "credit",
            offer_bonus_idempotency_key(purchase),
            description=f"Offer bonus: {purchase.offer_bonus_coins} coins",
        )
    now = datetime.now(timezone.utc)
    PersonalizedOfferService(db, now).convert(purchase)
    purchase.payment_status = "paid"
    purchase.provider_payment_id = payment_id
    purchase.paid_at = now
    db.flush()
    # Invoice intent creation is deliberately isolated in a savepoint. A
    # transient invoice/outbox failure must not roll back an already verified
    # payment settlement; the outbox intent can be retried independently.
    from app.core.config import settings
    if settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        try:
            from app.services.wallet_invoice_intent_service import create_wallet_invoice_intent
            with db.begin_nested():
                create_wallet_invoice_intent(db, purchase)
        except Exception:
            logger.exception("Invoice intent creation deferred after settled payment")
    return SettledPurchase(PurchaseTerms.from_purchase(purchase), purchase.total_coins, wallet.balance_coins)
