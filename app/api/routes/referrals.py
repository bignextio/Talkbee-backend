
"""JWT-protected referral APIs. Reward qualification is server-only."""

import logging

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.models.referral import Referral, ReferralReward
from app.models.user import User
from app.schemas.referral import (
    MyReferralResponse,
    ReferralClaimResponse,
    ReferralCodeRequest,
    ReferralData,
    ReferralHistoryResponse,
    ReferralStatsResponse,
    ReferralValidationResponse,
)
from app.services.referral_service import (
    active_code,
    claim_referral,
    get_user_code,
    referral_link,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/referrals",
    tags=["Referrals"],
)


# --------------------------------------------------
# GET MY REFERRAL CODE
# --------------------------------------------------

@router.get(
    "/me",
    response_model=MyReferralResponse,
    summary="Get My Referral Code",
    description=(
        "Returns the authenticated user's unique referral code, "
        "active flag and configurable share link."
    ),
    responses={
        503: {
            "description": "Referral storage unavailable."
        },
    },
)
def get_my_referral(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        code = get_user_code(db, current_user.id)

        response = MyReferralResponse(
            data={
                "referral_code": code.referral_code,
                "referral_link": referral_link(
                    code.referral_code
                ),
                "is_active": code.is_active,
            }
        )

        db.commit()

        return response

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Referral code retrieval failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            503,
            "referral.storage_unavailable",
        ) from exc


# --------------------------------------------------
# GET REFERRAL STATISTICS
# --------------------------------------------------

@router.get(
    "/me/stats",
    response_model=ReferralStatsResponse,
    summary="Get My Referral Statistics",
    description=(
        "Returns referrals made by the authenticated user, "
        "qualified or rewarded referrals, and all credited "
        "referral bonus coins earned by this user."
    ),
    responses={
        503: {
            "description": "Referral storage unavailable."
        },
    },
)
def get_referral_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        total = db.scalar(
            select(func.count())
            .select_from(Referral)
            .where(
                Referral.referrer_user_id == current_user.id
            )
        ) or 0

        successful = db.scalar(
            select(func.count())
            .select_from(Referral)
            .where(
                Referral.referrer_user_id == current_user.id,
                Referral.status.in_(
                    ["qualified", "rewarded"]
                ),
            )
        ) or 0

        earned = db.scalar(
            select(
                func.coalesce(
                    func.sum(ReferralReward.coins),
                    0,
                )
            ).where(
                ReferralReward.user_id == current_user.id,
                ReferralReward.status == "credited",
            )
        )

        return ReferralStatsResponse(
            data={
                "total_referrals": total,
                "successful_referrals": successful,
                "coins_earned": earned,
            }
        )

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Referral statistics retrieval failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            503,
            "referral.storage_unavailable",
        ) from exc


# --------------------------------------------------
# GET REFERRAL HISTORY
# --------------------------------------------------

@router.get(
    "/history",
    response_model=ReferralHistoryResponse,
    summary="Get My Referral History",
    description=(
        "Returns only referrals involving the authenticated user, "
        "newest first, with their reward amount and linked wallet "
        "transaction. Does not expose emails or contact details."
    ),
    responses={
        503: {
            "description": "Referral storage unavailable."
        },
    },
)
def get_referral_history(
    page: int = Query(
        1,
        ge=1,
        description="One-based page number.",
    ),
    limit: int = Query(
        20,
        ge=1,
        le=100,
        description="Maximum referrals per page, up to 100.",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        owned = or_(
            Referral.referrer_user_id == current_user.id,
            Referral.referred_user_id == current_user.id,
        )

        total = db.scalar(
            select(func.count())
            .select_from(Referral)
            .where(owned)
        ) or 0

        rows = db.execute(
            select(Referral, ReferralReward)
            .outerjoin(
                ReferralReward,
                (
                    (
                        ReferralReward.referral_id
                        == Referral.id
                    )
                    & (
                        ReferralReward.user_id
                        == current_user.id
                    )
                    & (
                        ReferralReward.status == "credited"
                    )
                ),
            )
            .where(owned)
            .order_by(
                Referral.created_at.desc(),
                Referral.id.desc(),
            )
            .offset((page - 1) * limit)
            .limit(limit)
        ).all()

        items = [
            {
                **ReferralData.model_validate(
                    row
                ).model_dump(),

                "role": (
                    "referrer"
                    if row.referrer_user_id == current_user.id
                    else "referred"
                ),

                "coins_earned": (
                    reward.coins if reward else 0
                ),

                "wallet_transaction_id": (
                    reward.wallet_transaction_id
                    if reward
                    else None
                ),
            }
            for row, reward in rows
        ]

        return ReferralHistoryResponse(
            data={
                "items": items,
                "total": total,
                "page": page,
                "limit": limit,
            }
        )

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Referral history retrieval failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            503,
            "referral.storage_unavailable",
        ) from exc


# --------------------------------------------------
# VALIDATE REFERRAL CODE
# --------------------------------------------------

@router.post(
    "/validate",
    response_model=ReferralValidationResponse,
    summary="Validate Referral Code",
    description=(
        "Checks whether a normalized referral code belongs "
        "to another active user and is enabled. Validation "
        "never attributes a referral or credits coins."
    ),
    responses={
        503: {
            "description": "Referral storage unavailable."
        },
    },
)
def validate_referral(
    request: ReferralCodeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        code = active_code(
            db,
            request.referral_code,
        )

        return ReferralValidationResponse(
            data={
                "valid": (
                    code is not None
                    and code.user_id != current_user.id
                )
            }
        )

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Referral code validation failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            503,
            "referral.storage_unavailable",
        ) from exc


# --------------------------------------------------
# CLAIM REFERRAL CODE
# --------------------------------------------------

@router.post(
    "/claim",
    response_model=ReferralClaimResponse,
    status_code=201,
    summary="Claim Referral Code",
    description=(
        "Associates the authenticated newly registered account "
        "with exactly one referrer during its server-issued "
        "claim window. Existing accounts and self-referrals "
        "are rejected. No reward is credited here."
    ),
    responses={
        403: {
            "description": "Account is not eligible."
        },
        404: {
            "description": "Code is invalid or inactive."
        },
        409: {
            "description": "Referral already claimed."
        },
        503: {
            "description": "Referral storage unavailable."
        },
    },
)
def claim_my_referral(
    request: ReferralCodeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        referral = claim_referral(
            db,
            current_user.id,
            request.referral_code,
        )

        response = ReferralClaimResponse(
            data=ReferralData.model_validate(referral)
        )

        db.commit()

        return response

    except HTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.warning(
            "Referral claim failed (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            503,
            "referral.storage_unavailable",
        ) from exc
