"""Authenticated wallet and coin ledger endpoints."""

import logging
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.models.wallet_transaction import WalletTransaction
from app.schemas.wallet import (
    WalletBalanceResponse,
    WalletTransactionResponse,
)
from app.services.wallet_service import get_or_create_wallet
from app.models.coin_package import CoinPackage
from app.models.coin_purchase import CoinPurchase
from app.schemas.wallet import (
    CoinPackageData, CoinPackageListResponse, CoinPackageResponse,
    CoinPurchaseCreate, CoinPurchaseData, CoinPurchaseResponse,
)


logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/v1/wallet",
    tags=["Wallet"],
)


WALLET_DESCRIPTION_KEYS = {
    "TalkBee audio call": "wallet.description.audio_call",
    "TalkBee video call": "wallet.description.video_call",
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
        "balance for the authenticated user. If no wallet "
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
        },
    }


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

    return {
        "success": True,
        "data": {
            "items": [
                {
                    "id": row.id,
                    "type": row.transaction_type,
                    "amount_coins": row.amount_coins,
                    "description": localize_wallet_description(
                        row.description,
                        language,
                    ),
                    "call_id": row.call_id,
                    "created_at": row.created_at,
                }
                for row in entries
            ],
            "total": total,
            "page": page,
            "limit": limit,
        },
    }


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
    description="Creates a pending purchase for the authenticated user using database package pricing and coin quantities. Does not credit coins or change the wallet ledger. Requires a Bearer access token.",
    responses={401: {"description": "Authentication required."}, 404: {"description": "Active package not found."}, 503: {"description": "Purchase storage is temporarily unavailable."}},
)
def initiate_coin_purchase(
    request: CoinPurchaseCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CoinPurchaseResponse:
    package = _active_package(db, request.package_id)
    # Capture the selected values before committing or reloading the catalog.
    package_data = CoinPackageData.model_validate(package)
    purchase = CoinPurchase(
        user_id=current_user.id,
        package_id=package.id,
        purchase_reference=f"TB-{uuid4().hex}",
        coin_amount=package.coin_amount,
        bonus_coins=package.bonus_coins,
        total_coins=package.coin_amount + package.bonus_coins,
        amount=package.price,
        currency=package.currency,
        payment_status="pending",
    )
    try:
        db.add(purchase)
        db.flush()
        data = CoinPurchaseData(
            purchase_id=purchase.id,
            purchase_reference=purchase.purchase_reference,
            payment_status=purchase.payment_status,
            package=package_data,
        )
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.warning("Coin purchase initiation failed (%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Coin purchase is temporarily unavailable") from exc
    return CoinPurchaseResponse(message="Coin purchase initiated successfully", data=data)
