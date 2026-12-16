"""Authenticated personalized coin offer endpoints: /api/v1/wallet/offers."""

import logging
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.promotional_offer import OFFER_STATUSES, UserPersonalizedOffer
from app.models.user import User
from app.schemas.offer import (
    OfferPackageData,
    PersonalizedOfferData,
    PersonalizedOfferHistoryResponse,
    PersonalizedOfferListResponse,
    PersonalizedOfferResponse,
)
from app.schemas.wallet import CoinPackageData, CoinPurchaseData, CoinPurchaseOfferData, CoinPurchaseResponse
from app.services.offer_purchase_service import InitiatedOfferPurchase, initiate_offer_purchase
from app.services.personalized_offer_service import OfferError, PersonalizedOfferService, localized_offer_text

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/wallet/offers", tags=["Wallet Offers"])

HISTORY_STATUSES = ("converted", "expired", "dismissed", "cancelled")

_ERRORS = {
    401: {"description": "Authentication required."},
    404: {"description": "No such offer for this user."},
    503: {"description": "Offers are temporarily unavailable."},
}
_STATE_ERRORS = {
    **_ERRORS,
    409: {"description": "Offer was already used, dismissed or cancelled."},
    410: {"description": "Offer has expired."},
}


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)  # DB values carry the session time zone


def offer_data(offer: UserPersonalizedOffer, language: str, now: datetime) -> PersonalizedOfferData:
    title, description = localized_offer_text(offer, language)
    original = Decimal(offer.original_price)
    discounted = None if offer.discounted_price is None else Decimal(offer.discounted_price)
    discount = Decimal("0") if discounted is None else ((original - discounted) / original * 100).quantize(Decimal("0.01"))
    params = (offer.offer_metadata or {}).get("params") or {}
    try:
        bonus_percentage = Decimal(str(params["bonus_percentage"]))
    except (KeyError, ArithmeticError, ValueError):
        bonus_percentage = (Decimal(offer.bonus_coins) / offer.coin_amount * 100).quantize(Decimal("0.01"))
    offer_type = "bonus_discount" if offer.bonus_coins and discounted else ("discount" if discounted else "bonus")
    expires_at = _aware(offer.expires_at)
    remaining = int((expires_at - now).total_seconds()) if offer.is_open else 0
    return PersonalizedOfferData(
        id=offer.id,
        title=title,
        description=description,
        offer_type=offer_type,
        target_rule=offer.target_rule,
        status=offer.status,
        package=OfferPackageData(
            id=offer.package_id, name=offer.package_name,
            coin_amount=offer.coin_amount, bonus_coins=offer.package_bonus_coins,
        ),
        currency=offer.currency,
        original_price=original,
        discounted_price=discounted,
        final_price=discounted if discounted is not None else original,
        discount_percentage=discount,
        bonus_percentage=bonus_percentage,
        bonus_coins=offer.bonus_coins,
        total_coins=offer.total_coins,
        generated_at=_aware(offer.generated_at),
        expires_at=expires_at,
        server_time=now,
        seconds_remaining=max(0, remaining),
        viewed_at=_aware(offer.viewed_at),
        clicked_at=_aware(offer.clicked_at),
        converted_at=_aware(offer.converted_at),
        dismissed_at=_aware(offer.dismissed_at),
        expired_at=_aware(offer.expired_at),
        purchase_id=offer.purchase_id,
    )


def offer_purchase_response(result: InitiatedOfferPurchase, language: str) -> CoinPurchaseResponse:
    purchase, offer = result.purchase, result.offer
    data = CoinPurchaseData(
        purchase_id=purchase.id,
        purchase_reference=purchase.purchase_reference,
        payment_status=purchase.payment_status,
        package=CoinPackageData.model_validate(result.package),
        razorpay_order_id=purchase.provider_order_id,
        razorpay_key_id=settings.RAZORPAY_KEY_ID,
        amount=result.amount_paise,
        currency=result.currency,
        offer=CoinPurchaseOfferData(
            offer_id=offer.id,
            original_price=offer.original_price,
            final_price=purchase.amount,
            offer_bonus_coins=purchase.offer_bonus_coins,
            total_coins=purchase.total_coins,
            expires_at=_aware(offer.expires_at),
        ),
    )
    return CoinPurchaseResponse(message=translate("offers.purchase_initiated", language), data=data)


def _fail(db: Session, error: OfferError):
    # Keep side effects such as marking the offer expired.
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
    raise LocalizedHTTPException(status_code=error.status_code, message_key=error.message_key) from error


def _unavailable(db: Session, exc: SQLAlchemyError, action: str):
    db.rollback()
    logger.warning("Offer %s failed (%s)", action, type(exc).__name__)
    raise LocalizedHTTPException(status_code=503, message_key="offers.unavailable") from exc


@router.get(
    "",
    response_model=PersonalizedOfferListResponse,
    summary="List My Active Offers",
    description=(
        "Returns the authenticated user's unexpired personalized offers, soonest expiry first. "
        "Expired offers are marked expired first and never returned here. Offers are generated "
        "in the background; this endpoint never creates one."
    ),
    responses=_ERRORS,
)
def list_my_offers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> PersonalizedOfferListResponse:
    now = datetime.now(timezone.utc)
    service = PersonalizedOfferService(db, now)
    try:
        service.expire_for_user(current_user.id)
        offers = service.active_offers(current_user.id)
        data = [offer_data(offer, language, now) for offer in offers]
        db.commit()
    except SQLAlchemyError as exc:
        _unavailable(db, exc, "list")
    return PersonalizedOfferListResponse(message=translate("offers.list_success", language), data=data)


@router.get(
    "/history",
    response_model=PersonalizedOfferHistoryResponse,
    summary="List My Offer History",
    description=(
        "Pages through offers the user has viewed, converted or dismissed, and offers that "
        "expired or were cancelled, newest first. Filter with `status`."
    ),
    responses={**_ERRORS, 422: {"description": "Invalid pagination or status."}},
)
def list_my_offer_history(
    page: int = Query(default=1, ge=1, description="One-based page number."),
    limit: int = Query(default=20, ge=1, le=100, description="Offers per page (1–100)."),
    status: str | None = Query(
        default=None, description=f"Optional status filter: {', '.join(OFFER_STATUSES)}.",
        pattern="^(" + "|".join(OFFER_STATUSES) + ")$",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> PersonalizedOfferHistoryResponse:
    now = datetime.now(timezone.utc)
    try:
        PersonalizedOfferService(db, now).expire_for_user(current_user.id)
        query = select(UserPersonalizedOffer).where(
            UserPersonalizedOffer.user_id == current_user.id,
            or_(
                UserPersonalizedOffer.status.in_(HISTORY_STATUSES),
                UserPersonalizedOffer.viewed_at.is_not(None),
            ),
        )
        if status is not None:
            query = query.where(UserPersonalizedOffer.status == status)
        total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
        offers = db.scalars(
            query.order_by(UserPersonalizedOffer.generated_at.desc(), UserPersonalizedOffer.id.desc())
            .offset((page - 1) * limit).limit(limit)
        ).all()
        items = [offer_data(offer, language, now) for offer in offers]
        db.commit()
    except SQLAlchemyError as exc:
        _unavailable(db, exc, "history")
    return PersonalizedOfferHistoryResponse(
        message=translate("offers.history_success", language),
        data={"items": items, "total": total, "page": page, "limit": limit},
    )


@router.get(
    "/{offer_id}",
    response_model=PersonalizedOfferResponse,
    summary="Get Offer Details",
    description="Returns one of the user's offers in any status. An overdue offer is returned as expired.",
    responses=_ERRORS,
)
def get_my_offer(
    offer_id: UUID = Path(description="Personalized offer id."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> PersonalizedOfferResponse:
    now = datetime.now(timezone.utc)
    service = PersonalizedOfferService(db, now)
    try:
        service.expire_for_user(current_user.id)
        offer = service.owned_offer(current_user.id, offer_id)
        data = offer_data(offer, language, now)
        db.commit()
    except OfferError as error:
        _fail(db, error)
    except SQLAlchemyError as exc:
        _unavailable(db, exc, "detail")
    return PersonalizedOfferResponse(message=translate("offers.detail_success", language), data=data)


def _transition(action: str, message_key: str):
    def handler(
        offer_id: UUID = Path(description="Personalized offer id."),
        current_user: User = Depends(get_current_user),
        db: Session = Depends(get_db),
        language: str = Depends(get_request_language),
    ) -> PersonalizedOfferResponse:
        now = datetime.now(timezone.utc)
        service = PersonalizedOfferService(db, now)
        try:
            offer = getattr(service, action)(current_user.id, offer_id)
            data = offer_data(offer, language, now)
            db.commit()
        except OfferError as error:
            _fail(db, error)
        except SQLAlchemyError as exc:
            _unavailable(db, exc, action)
        return PersonalizedOfferResponse(message=translate(message_key, language), data=data)

    handler.__name__ = f"offer_{action}"
    return handler


router.add_api_route(
    "/{offer_id}/view", _transition("mark_viewed", "offers.viewed"), methods=["POST"],
    response_model=PersonalizedOfferResponse, summary="Track Offer View",
    description="Records the first impression of an open offer (`active` → `viewed`). Safe to repeat.",
    responses=_STATE_ERRORS,
)
router.add_api_route(
    "/{offer_id}/click", _transition("mark_clicked", "offers.clicked"), methods=["POST"],
    response_model=PersonalizedOfferResponse, summary="Track Offer Click",
    description="Records a tap on an open offer (status `clicked`). Safe to repeat.",
    responses=_STATE_ERRORS,
)
router.add_api_route(
    "/{offer_id}/dismiss", _transition("dismiss", "offers.dismissed"), methods=["POST"],
    response_model=PersonalizedOfferResponse, summary="Dismiss Offer",
    description="Hides an open offer for good (status `dismissed`).",
    responses=_STATE_ERRORS,
)


@router.post(
    "/{offer_id}/purchase",
    response_model=CoinPurchaseResponse,
    status_code=201,
    summary="Buy Offer",
    description=(
        "Starts a coin purchase at the offer's price, using the same Razorpay flow as "
        "`/api/v1/wallet/purchase/initiate`. Open Checkout with the returned order, then call "
        "`/api/v1/wallet/purchase/verify`; the package coins and the offer bonus are credited "
        "only after verification, exactly once. Calling this again while the payment is pending "
        "returns the same order. Prices and bonus coins come from the server, never the app."
    ),
    responses={
        **_STATE_ERRORS,
        502: {"description": "Razorpay could not create the order."},
        503: {"description": "Payments are not configured or storage is unavailable."},
    },
)
def purchase_my_offer(
    offer_id: UUID = Path(description="Personalized offer id."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> CoinPurchaseResponse:
    try:
        result = initiate_offer_purchase(db, current_user.id, offer_id)
        response = offer_purchase_response(result, language)
        db.commit()
    except OfferError as error:
        _fail(db, error)
    except SQLAlchemyError as exc:
        _unavailable(db, exc, "purchase")
    return response
