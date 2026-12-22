"""Start a coin purchase from a personalized offer.

The price and coins come only from the offer snapshot stored on the server;
nothing the app sends changes them. One offer maps to one pending Razorpay
order at a time: retries return the same order instead of creating another
discounted one, and the offer row lock serializes concurrent attempts.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from uuid import uuid4

from sqlalchemy.orm import Session

from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import UserPersonalizedOffer
from app.services import razorpay_service
from app.services.personalized_offer_service import OfferError, PersonalizedOfferService, add_offer_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class InitiatedOfferPurchase:
    purchase: CoinPurchase
    offer: UserPersonalizedOffer
    package: CoinPackage
    amount_paise: int
    currency: str
    reused: bool


def initiate_offer_purchase(db: Session, user_id: uuid.UUID, offer_id: uuid.UUID) -> InitiatedOfferPurchase:
    """Lock the offer, then reuse its pending purchase or create one.

    Holds the offer row lock across the Razorpay order call (bounded by
    RAZORPAY_TIMEOUT_SECONDS) so two taps can't create two orders. The
    caller commits; on OfferError it should commit too (to keep expiry).
    """
    service = PersonalizedOfferService(db)
    offer = service.lock_for_purchase(user_id, offer_id)
    package = db.get(CoinPackage, offer.package_id)

    if offer.pending_purchase_id is not None:
        existing = db.get(CoinPurchase, offer.pending_purchase_id)
        if existing is not None and existing.payment_status == "pending" and existing.payment_provider != "razorpay":
            raise OfferError(409, "offers.not_available")
        if existing is not None and existing.payment_status == "pending" and existing.provider_order_id:
            return InitiatedOfferPurchase(
                existing, offer, package, razorpay_service.to_minor_units(existing.amount), existing.currency, True,
            )
        if existing is not None and existing.payment_status == "paid":
            raise OfferError(409, "offers.already_converted")

    if not razorpay_service.is_configured():
        logger.error("Offer purchase requested but Razorpay is not configured")
        raise OfferError(503, "offers.payments_unavailable")

    price = offer.final_price
    reference = f"TB-{uuid4().hex}"
    try:
        order = razorpay_service.create_order(
            amount=price,
            currency=offer.currency,
            receipt=reference,
            notes={
                "purchase_reference": reference,
                "package_id": str(offer.package_id),
                "personalized_offer_id": str(offer.id),
            },
        )
    except razorpay_service.RazorpayAPIError as exc:
        raise OfferError(502, "offers.payment_start_failed") from exc

    purchase = CoinPurchase(
        user_id=user_id,
        package_id=offer.package_id,
        purchase_reference=reference,
        coin_amount=offer.coin_amount,
        bonus_coins=offer.package_bonus_coins,
        offer_bonus_coins=offer.bonus_coins,
        total_coins=offer.total_coins,
        amount=price,
        original_amount=offer.original_price,
        currency=offer.currency,
        payment_status="pending",
        payment_provider="razorpay",
        provider_order_id=order.order_id,
        personalized_offer_id=offer.id,
    )
    db.add(purchase)
    db.flush()
    offer.pending_purchase_id = purchase.id
    add_offer_event(db, offer, "purchase_initiated", actor="user", details={
        "purchase_id": str(purchase.id), "amount": str(price), "razorpay_order_id": order.order_id,
    })
    db.flush()
    logger.info("Offer purchase %s initiated for offer %s", purchase.id, offer.id)
    return InitiatedOfferPurchase(purchase, offer, package, order.amount_paise, order.currency, False)
