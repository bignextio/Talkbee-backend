"""Authenticated wallet and coin ledger endpoints."""

import logging
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.models.wallet_invoice import WalletInvoice
from app.models.wallet_transaction import WalletTransaction
from app.schemas.wallet import (
    WalletBalanceResponse,
    WalletTransactionResponse,
)
from app.services.wallet_service import (
    PROMO_EXPIRY_DESCRIPTION,
    coin_count,
    expire_due_promo_coins,
    get_or_create_wallet,
    promo_balance,
)
from app.models.registration_bonus import BonusGrant, BonusCampaign
from app.schemas.registration_bonus import BonusHistoryResponse
from app.services.registration_bonus_service import bonus_grant_status
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.models.promotional_offer import UserPersonalizedOffer
from app.schemas.wallet import (
    CoinPackageData, CoinPackageListResponse, CoinPackageResponse,
    CoinPurchaseCreate, CoinPurchaseData, CoinPurchaseResponse,
    CoinPurchaseVerifyData, CoinPurchaseVerifyRequest, CoinPurchaseVerifyResponse,
)
from app.services import razorpay_service
from app.schemas.payment_evidence import MalformedEvidence, check_identifier
from app.services import razorpay_payment_service as payments
from app.services.coin_purchase_service import (
    CapturePending,
    purchase_id_from_idempotency_key,
    settle_paid_purchase,
)
from app.services.purchase_revalidation import PurchaseTerms


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/wallet",
    tags=["Wallet"],
)


WALLET_DESCRIPTION_KEYS = {
    "TalkBee audio call": "wallet.description.audio_call",
    "TalkBee video call": "wallet.description.video_call",
    PROMO_EXPIRY_DESCRIPTION: "wallet.description.promo_expired",
}


def localize_wallet_description(
    description: str | None,
    language: str,
) -> str | None:
    """Translate recognized system-generated ledger descriptions."""

    if description is None:
        return None

    message_key = WALLET_DESCRIPTION_KEYS.get(description)

    if message_key is None:
        return description

    return translate(message_key, language)


@router.get(
    "",
    response_model=WalletBalanceResponse,
    summary="Get My Wallet Balance",
    description=(
        "Returns the wallet ID, owner ID, and integer coin "
        "balance for the authenticated user, split into "
        "promotional (bonus) and purchased coins; promotional "
        "coins are spent first and expire. If no wallet "
        "exists, an empty zero-balance wallet is created "
        "atomically; existing balances are never changed."
    ),
    responses={
        200: {
            "description": "Wallet balance returned."
        },
        401: {
            "description": "Authentication required."
        },
        503: {
            "description": (
                "Wallet storage is temporarily unavailable."
            )
        },
    },
)
def get_wallet(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        wallet = get_or_create_wallet(
            db,
            current_user.id,
        )
        if promo_balance(wallet) > 0:
            # Show the balance without promotional coins that already expired.
            expire_due_promo_coins(db, current_user.id)

        promo_expires_at = (
            db.scalar(
                select(func.min(BonusGrant.expires_at)).where(
                    BonusGrant.wallet_id == wallet.id,
                    BonusGrant.coins_remaining > 0,
                )
            )
            if promo_balance(wallet) > 0
            else None
        )

        db.commit()

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Wallet balance query failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="wallet.balance_unavailable",
        ) from exc

    return {
        "success": True,
        "data": {
            "wallet_id": wallet.id,
            "user_id": wallet.user_id,
            "balance_coins": wallet.balance_coins,
            "promo_balance_coins": promo_balance(wallet),
            "purchased_balance_coins": wallet.balance_coins - promo_balance(wallet),
            "promo_expires_at": promo_expires_at,
        },
    }


def _issued_invoices(db: Session, user_id: UUID, entries) -> dict:
    """Issued invoices for the purchase credits on this page, by purchase id.

    One query for the whole page. A purchase credit's idempotency key names
    its purchase, and an invoice belongs to exactly one purchase; the user
    filter keeps another account's invoice out even if keys were ever reused.
    """
    purchase_ids = {
        purchase_id
        for row in entries
        if (purchase_id := purchase_id_from_idempotency_key(
            getattr(row, "idempotency_key", None)
        )) is not None
    }
    if not purchase_ids:
        return {}
    rows = db.execute(
        select(
            WalletInvoice.purchase_id,
            WalletInvoice.id,
            WalletInvoice.invoice_number,
        ).where(
            WalletInvoice.user_id == user_id,
            WalletInvoice.purchase_id.in_(purchase_ids),
            WalletInvoice.status == "issued",
        )
    ).all()
    return {row.purchase_id: row for row in rows}


def _invoice_fields(invoices: dict, row) -> dict:
    invoice = invoices.get(
        purchase_id_from_idempotency_key(getattr(row, "idempotency_key", None))
    )
    if invoice is None:
        return {"invoice_id": None, "invoice_number": None}
    return {"invoice_id": invoice.id, "invoice_number": invoice.invoice_number}


@router.get(
    "/transactions",
    response_model=WalletTransactionResponse,
    summary="List My Wallet Transactions",
    description=(
        "Lists the authenticated user's immutable wallet ledger "
        "entries newest first. Amounts are positive integer coins; "
        "transaction type indicates debit or credit. Call IDs are "
        "null for transactions not associated with calls."
    ),
    responses={
        200: {
            "description": (
                "Page of the authenticated user's wallet transactions."
            )
        },
        401: {
            "description": "Authentication required."
        },
        422: {
            "description": "Invalid pagination values."
        },
    },
)
def list_wallet_transactions(
    page: int = Query(
        default=1,
        ge=1,
        description="One-based page number.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum transactions per page (1–100).",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    base = select(WalletTransaction).where(
        WalletTransaction.user_id == current_user.id
    )

    total = db.scalar(
        select(func.count()).select_from(
            base.subquery()
        )
    ) or 0

    entries = db.scalars(
        base.order_by(
            WalletTransaction.created_at.desc(),
            WalletTransaction.id.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    ).all()
    invoices = _issued_invoices(db, current_user.id, entries)

    return {
        "success": True,
        "data": {
            "items": [
                {
                    "id": row.id,
                    "type": row.transaction_type,
                    "amount_coins": row.amount_coins,
                    "promo_coins": coin_count(getattr(row, "promo_coins", 0)),
                    "description": localize_wallet_description(
                        row.description,
                        language,
                    ),
                    "call_id": row.call_id,
                    "created_at": row.created_at,
                    **_invoice_fields(invoices, row),
                }
                for row in entries
            ],
            "total": total,
            "page": page,
            "limit": limit,
        },
    }


@router.get(
    "/bonus-history",
    response_model=BonusHistoryResponse,
    summary="List My Bonus Coins",
    description=(
        "Lists promotional bonus coins credited to the authenticated "
        "user, newest first: the registration bonus with its amount, "
        "remaining, spent and expired coins, expiry, campaign and wallet "
        "ledger entry. Requires a Bearer access token. Request body: none."
    ),
    responses={
        200: {"description": "The user's bonuses."},
        401: {"description": "Authentication required."},
    },
)
def list_bonus_history(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    rows = db.execute(
        select(BonusGrant, BonusCampaign.campaign_code)
        .join(BonusCampaign, BonusCampaign.id == BonusGrant.campaign_id)
        .where(BonusGrant.user_id == current_user.id)
        .order_by(BonusGrant.created_at.desc(), BonusGrant.id.desc())
    ).all()
    items = []
    for grant, campaign_code in rows:
        overdue = grant.coins_remaining if grant.expires_at <= now else 0
        expired = grant.coins_expired + overdue
        remaining = grant.coins_remaining - overdue
        items.append({
            "id": grant.id,
            "bonus_type": "REGISTRATION_BONUS",
            "transaction_type": "registration_bonus",
            "wallet_transaction_id": grant.wallet_transaction_id,
            "status": "SUCCESS",
            "coins": grant.coins_granted,
            "coins_remaining": remaining,
            "coins_used": grant.coins_granted - expired - remaining,
            "coins_expired": expired,
            "grant_status": bonus_grant_status(grant, now),
            "expires_at": grant.expires_at,
            "description": grant.description,
            "message": grant.notification_message,
            "campaign_code": campaign_code,
            "created_at": grant.created_at,
        })
    return {"success": True, "data": {"items": items, "total": len(items)}}


@router.get(
    "/packages",
    response_model=CoinPackageListResponse,
    summary="List Available Coin Packages",
    description="Returns active coin packages ordered by display order, including database prices and total coins. Requires a Bearer access token.",
    responses={401: {"description": "Authentication required."}},
)
def list_coin_packages(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CoinPackageListResponse:
    statement = (
        select(CoinPackage)
        .where(CoinPackage.is_active.is_(True))
        .order_by(CoinPackage.display_order, CoinPackage.id)
    )
    return CoinPackageListResponse(
        message="Coin packages retrieved successfully",
        data=db.scalars(statement).all(),
    )


def _active_package(db: Session, package_id: UUID) -> CoinPackage:
    package = db.scalar(select(CoinPackage).where(
        CoinPackage.id == package_id, CoinPackage.is_active.is_(True),
    ))
    if package is None:
        raise HTTPException(status_code=404, detail="Coin package not found")
    return package


@router.get(
    "/packages/{package_id}", response_model=CoinPackageResponse,
    summary="Get Coin Package Details",
    description="Returns the selected active coin package and its total coins. Requires a Bearer access token.",
    responses={401: {"description": "Authentication required."}, 404: {"description": "Active package not found."}},
)
def get_coin_package(
    package_id: UUID = Path(description="UUID of the active coin package."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CoinPackageResponse:
    return CoinPackageResponse(
        message="Coin package retrieved successfully",
        data=_active_package(db, package_id),
    )


@router.post(
    "/purchase/initiate", response_model=CoinPurchaseResponse, status_code=201,
    summary="Initiate Coin Purchase",
    description=(
        "Creates a pending purchase priced from the database and a matching Razorpay order. "
        "With `offer_id`, applies that personalized offer's server-side price and bonus "
        "(same as `POST /api/v1/wallet/offers/{offer_id}/purchase`). "
        "Open Razorpay Checkout with the returned `razorpay_key_id` and `razorpay_order_id`, "
        "then call `/purchase/verify`. Does not credit coins. Requires a Bearer access token."
    ),
    responses={
        401: {"description": "Authentication required."},
        404: {"description": "Active package not found."},
        502: {"description": "Razorpay could not create the order."},
        503: {"description": "Payments are not configured or purchase storage is unavailable."},
    },
)
def initiate_coin_purchase(
    request: CoinPurchaseCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
) -> CoinPurchaseResponse:
    if request.offer_id is not None:
        return _initiate_offer_purchase(request, current_user, db, language)
    package = _active_package(db, request.package_id)
    # Capture the selected values before committing or reloading the catalog.
    package_data = CoinPackageData.model_validate(package)
    if not razorpay_service.is_configured():
        logger.error("Coin purchase requested but Razorpay is not configured")
        raise HTTPException(status_code=503, detail="Payments are temporarily unavailable")

    purchase_reference = f"TB-{uuid4().hex}"
    # Create the gateway order before touching the DB so no transaction is
    # held open across the network call.
    try:
        order = razorpay_service.create_order(
            amount=package.price,
            currency=package.currency,
            receipt=purchase_reference,
            notes={"purchase_reference": purchase_reference, "package_id": str(package.id)},
        )
    except razorpay_service.RazorpayAPIError as exc:
        raise HTTPException(status_code=502, detail="Could not start the payment. Please try again.") from exc

    purchase = CoinPurchase(
        user_id=current_user.id,
        package_id=package.id,
        purchase_reference=purchase_reference,
        coin_amount=package.coin_amount,
        bonus_coins=package.bonus_coins,
        total_coins=package.coin_amount + package.bonus_coins,
        amount=package.price,
        currency=package.currency,
        payment_status="pending",
        payment_provider="razorpay",
        provider_order_id=order.order_id,
    )
    try:
        db.add(purchase)
        db.flush()
        data = CoinPurchaseData(
            purchase_id=purchase.id,
            purchase_reference=purchase.purchase_reference,
            payment_status=purchase.payment_status,
            package=package_data,
            razorpay_order_id=order.order_id,
            razorpay_key_id=settings.RAZORPAY_KEY_ID,
            amount=order.amount_paise,
            currency=order.currency,
        )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Coin purchase initiation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Coin purchase is temporarily unavailable") from exc
    return CoinPurchaseResponse(message="Coin purchase initiated successfully", data=data)


def _initiate_offer_purchase(request, current_user, db, language) -> CoinPurchaseResponse:
    """Same flow as POST /wallet/offers/{offer_id}/purchase."""
    from app.api.routes.wallet_offers import offer_purchase_response
    from app.services.offer_purchase_service import initiate_offer_purchase
    from app.services.personalized_offer_service import OfferError

    try:
        offer = db.scalar(select(UserPersonalizedOffer.package_id).where(
            UserPersonalizedOffer.id == request.offer_id, UserPersonalizedOffer.user_id == current_user.id,
        ))
        if offer is not None and offer != request.package_id:
            raise OfferError(409, "offers.package_mismatch")
        result = initiate_offer_purchase(db, current_user.id, request.offer_id)
        response = offer_purchase_response(result, language)
        db.commit()
    except OfferError as error:
        try:
            db.commit()
        except SQLAlchemyError:
            db.rollback()
        raise LocalizedHTTPException(status_code=error.status_code, message_key=error.message_key) from error
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Offer purchase initiation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Coin purchase is temporarily unavailable") from exc
    return response


@router.post(
    "/purchase/verify", response_model=CoinPurchaseVerifyResponse,
    summary="Verify Coin Purchase",
    description=(
        "Confirms a Razorpay Checkout payment using the signature Checkout returned, "
        "checks capture with Razorpay and credits coins once. On 503 retain the purchase, "
        "order, payment and signature and retry verification without starting another payment. Requires a Bearer access token."
    ),
    responses={
        400: {"description": "Signature or order does not match this purchase."},
        401: {"description": "Authentication required."},
        404: {"description": "Purchase not found for this user."},
        409: {"description": "Purchase or payment conflict. Do not initiate another charge."},
        503: {"description": "Capture pending or verification unavailable. Retry the same verification."},
    },
)
def verify_coin_purchase(
    request: CoinPurchaseVerifyRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CoinPurchaseVerifyResponse:
    try:
        purchase = db.scalar(
            select(CoinPurchase).where(
                CoinPurchase.id == request.purchase_id, CoinPurchase.user_id == current_user.id,
            )
        )
        if purchase is None:
            raise HTTPException(status_code=404, detail="Coin purchase not found")
        if not settings.RAZORPAY_KEY_SECRET.strip():
            raise _unavailable()
        if not request.razorpay_signature.isascii() or not razorpay_service.verify_payment_signature(
            order_id=request.razorpay_order_id,
            payment_id=request.razorpay_payment_id,
            signature=request.razorpay_signature,
        ):
            raise HTTPException(status_code=400, detail="Payment could not be verified")
        if purchase.provider_order_id != request.razorpay_order_id:
            raise HTTPException(status_code=400, detail="Payment does not match this purchase")
        check_identifier(request.razorpay_order_id, "order")
        check_identifier(request.razorpay_payment_id, "pay")
        terms = PurchaseTerms.from_purchase(purchase)
    except MalformedEvidence:
        raise HTTPException(status_code=400, detail="Payment could not be verified") from None
    except SQLAlchemyError:
        raise _unavailable() from None
    finally:
        db.rollback()

    settled = _complete_payment(db, terms, request.razorpay_payment_id)
    return CoinPurchaseVerifyResponse(
        message="Coin purchase confirmed",
        data=CoinPurchaseVerifyData(
            purchase_id=settled.purchase.purchase_id,
            payment_status=settled.purchase.payment.payment_status,
            coins_credited=settled.coins_credited,
            balance_coins=settled.balance_coins,
            offer_bonus_coins=settled.purchase.offer_bonus_coins,
            personalized_offer_id=settled.purchase.personalized_offer_id,
        ),
    )


@router.post(
    "/purchase/razorpay-webhook", status_code=200, include_in_schema=False,
)
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str = Header(default=""),
    db: Session = Depends(get_db),
) -> dict:
    """Credit purchases Razorpay reports as paid even if the app never verified.

    Configure in the Razorpay dashboard with the `payment.captured` and
    `order.paid` events and the same secret as RAZORPAY_WEBHOOK_SECRET.
    """

    body = await request.body()
    return await run_in_threadpool(_process_webhook, db, body, x_razorpay_signature)


def _unavailable() -> LocalizedHTTPException:
    return LocalizedHTTPException(status_code=503, message_key="offers.payments_unavailable")


def _conflict() -> HTTPException:
    logger.warning("Payment verification conflict requires reconciliation")
    return HTTPException(status_code=409, detail="This purchase can no longer be completed")


def _process_webhook(db: Session, body: bytes, signature: str) -> dict:
    if not settings.RAZORPAY_WEBHOOK_SECRET.strip():
        raise _unavailable()
    try:
        event = payments.verify_webhook_payment(body=body, signature=signature)
    except payments.UnsupportedEvent:
        return {"status": "ignored"}
    except payments.IncompleteWebhook:
        raise _unavailable() from None
    except payments.ProviderError:
        raise HTTPException(status_code=400, detail="Invalid signature") from None
    except MalformedEvidence:
        raise HTTPException(status_code=400, detail="Invalid payment evidence") from None

    try:
        purchase = db.scalar(select(CoinPurchase).where(
            CoinPurchase.provider_order_id == event.data.order_id,
        ))
        if purchase is None:
            raise _unavailable()
        terms = PurchaseTerms.from_purchase(purchase)
        terms.check(event, event.data.payment_id)
    except SQLAlchemyError:
        raise _unavailable() from None
    except ValueError:
        raise _conflict() from None
    finally:
        db.rollback()
    _complete_payment(db, terms, event.data.payment_id)
    return {"status": "ok"}


def _complete_payment(db: Session, terms: PurchaseTerms, payment_id: str):
    try:
        settled = settle_paid_purchase(db, terms, payment_id)
        db.commit()
        return settled
    except payments.ProviderError as error:
        db.rollback()
        if error.reason == payments.Failure.ID_MISMATCH:
            raise _conflict() from None
        raise _unavailable() from None
    except IntegrityError as error:
        db.rollback()
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if constraint == "uq_coin_purchases_provider_payment_id":
            raise _conflict() from None
        raise _unavailable() from None
    except (CapturePending, MalformedEvidence, razorpay_service.RazorpayNotConfiguredError,
            SQLAlchemyError):
        db.rollback()
        raise _unavailable() from None
    except ValueError:
        db.rollback()
        raise _conflict() from None
    except Exception:
        db.rollback()
        raise
