"""API endpoints for authenticated account warnings."""

import logging
from math import ceil

from fastapi import APIRouter, Depends, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.dependencies import get_current_user, get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.schemas.user_report import ReportPagination
from app.schemas.warning import WarningListResponse
from app.services.warning_service import get_my_warnings


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/v1/warnings",
    tags=["Warnings"],
    responses={
        401: {"description": "Unauthorized"},
        403: {"description": "Forbidden"},
        503: {"description": "Service unavailable"},
    },
)


@router.get(
    "/me",
    response_model=WarningListResponse,
    summary="Retrieve my account warnings",
)
def list_my_warnings(
    page: int = Query(
    default=1,
    ge=1,
    description="One-based warning history page.",
),
limit: int = Query(
    default=20,
    ge=1,
    le=100,
    description="Number of account warnings per page.",
),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    language: str = Depends(get_request_language),
) -> WarningListResponse:
    """Retrieve warnings issued to the authenticated account."""

    try:
        warnings, total_count = get_my_warnings(
            db=db,
            user_id=current_user.id,
            language=language,
            page=page,
            limit=limit,
        )

        return WarningListResponse(
            success=True,
            message=translate(
                "warnings.list_success",
                language,
            ),
            data=warnings,
            pagination=ReportPagination(
                page=page,
                limit=limit,
                total_count=total_count,
                total_pages=ceil(total_count / limit),
            ),
        )

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Unable to retrieve account warnings (%s)",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="warnings.retrieve_failed",
        ) from exc