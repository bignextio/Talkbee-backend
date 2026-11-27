"""Authenticated wallet and coin ledger endpoints."""

import logging

from fastapi import APIRouter, Depends, Query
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