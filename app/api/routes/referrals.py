
"""BIGNEXT-52: Referral management API endpoints."""

import logging

from fastapi import APIRouter, Depends, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User

from app.schemas.referral import (
    ReferralCodeResponse,
    ReferralStatsResponse,
    ReferralHistoryResponse,
    ReferralValidateRequest,
    ReferralValidateResponse,
)

from app.services.referral_service import (
    get_or_create_referral_code,
    get_referral_stats,
    get_referral_history,
    validate_referral_code,
    InvalidReferralCodeError,
    ReferralUserNotFoundError,
    ReferralUserInactiveError,
    ReferralCodeGenerationError,
)


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/v1/referrals",
    tags=["Referrals"],
)


# --------------------------------------------------
# GET personal referral code
# --------------------------------------------------


@router.get(
    "/me",
    response_model=ReferralCodeResponse,
    summary="Get personal referral code",
    description=(
        "Return the authenticated user's personal referral "
        "code. Generate a unique code if one does not exist."
    ),
    responses={
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": "User is not eligible."
        },
        404: {
            "description": "Referral user not found."
        },
        503: {
            "description": "Referral service unavailable."
        },
    },
)
def get_my_referral_code(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    try:
        referral_code = get_or_create_referral_code(
            db,
            current_user.id,
        )

        result = {
            "success": True,
            "message": translate(
                "referral.code_retrieved_success",
                language,
            ),
            "data": {
                "referral_code": (
                    referral_code.referral_code
                ),
                "referral_link": None,
                "is_active": referral_code.is_active,
                "created_at": referral_code.created_at,
            },
        }

        db.commit()

        return result

    except ReferralUserNotFoundError:
        db.rollback()

        raise LocalizedHTTPException(
            status_code=404,
            message_key="referral.user_not_found",
        )

    except ReferralUserInactiveError:
        db.rollback()

        raise LocalizedHTTPException(
            status_code=403,
            message_key="referral.user_inactive",
        )

    except (
        ReferralCodeGenerationError,
        SQLAlchemyError,
    ) as exc:
        db.rollback()

        logger.error(
            "Referral code unavailable: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="referral.code_retrieve_failed",
        )


# --------------------------------------------------
# GET personal referral statistics
# --------------------------------------------------


@router.get(
    "/me/stats",
    response_model=ReferralStatsResponse,
    summary="Get personal referral statistics",
    description=(
        "Return total referrals, successful referrals "
        "and credited referral reward coins belonging "
        "to the authenticated referrer."
    ),
    responses={
        401: {
            "description": "Authentication required."
        },
        503: {
            "description": "Referral statistics unavailable."
        },
    },
)
def get_my_referral_stats(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    try:
        stats = get_referral_stats(
            db,
            current_user.id,
        )

        return {
            "success": True,
            "message": translate(
                "referral.stats_retrieved_success",
                language,
            ),
            "data": stats,
        }

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Referral statistics unavailable: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="referral.stats_retrieve_failed",
        )


# --------------------------------------------------
# GET personal referral history
# --------------------------------------------------


@router.get(
    "/history",
    response_model=ReferralHistoryResponse,
    summary="Get personal referral history",
    description=(
        "Return paginated outgoing referral records "
        "and credited reward coins belonging to "
        "the authenticated user."
    ),
    responses={
        401: {
            "description": "Authentication required."
        },
        422: {
            "description": "Invalid pagination parameters."
        },
        503: {
            "description": "Referral history unavailable."
        },
    },
)
def get_my_referral_history(
    page: int = Query(
        default=1,
        ge=1,
        description="Page number.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Number of records per page.",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    try:
        history = get_referral_history(
            db,
            current_user.id,
            page=page,
            limit=limit,
        )

        return {
            "success": True,
            "message": translate(
                "referral.history_retrieved_success",
                language,
            ),
            "data": history,
        }

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Referral history unavailable: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="referral.history_retrieve_failed",
        )


# --------------------------------------------------
# POST validate referral code
# --------------------------------------------------


@router.post(
    "/validate",
    response_model=ReferralValidateResponse,
    summary="Validate a referral code",
    description=(
        "Check whether a referral code exists, is active "
        "and belongs to an active user. Authentication "
        "is not required. Validation does not claim "
        "the referral or distribute rewards."
    ),
    responses={
        422: {
            "description": "Invalid referral code format."
        },
        503: {
            "description": "Referral validation unavailable."
        },
    },
)
def validate_code(
    request: ReferralValidateRequest,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    try:
        validate_referral_code(
            db,
            request.referral_code,
        )

        return {
            "success": True,
            "message": translate(
                "referral.code_valid",
                language,
            ),
            "data": {
                "referral_code": request.referral_code,
                "is_valid": True,
            },
        }

    except InvalidReferralCodeError:
        return {
            "success": True,
            "message": translate(
                "referral.code_invalid",
                language,
            ),
            "data": {
                "referral_code": request.referral_code,
                "is_valid": False,
            },
        }

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Referral validation unavailable: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="referral.validation_failed",
        )
