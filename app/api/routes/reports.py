"""Authenticated user and host reporting endpoints."""

import logging

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.schemas.user_report import (
    ReportCreate,
    ReportCreatedData,
    ReportCreateResponse,
    ReportListResponse,
)
from app.services.report_service import (
    create_report,
    get_my_reports,
)
from app.services.report_rate_limit_service import (
    enforce_report_rate_limit,
)


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/v1/reports",
    tags=["Reports"],
)


@router.post(
    "",
    response_model=ReportCreateResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(enforce_report_rate_limit)],
    summary="Submit a User or Host Report",
    description=(
        "Submit a report against another user or host. "
        "Authentication is required. "
        "If a call ID is supplied, both accounts must "
        "be participants in that call. "
        "New reports are created with pending status."
    ),
    responses={
        201: {
            "description": "Report submitted successfully."
        },
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": (
                "Inactive account or invalid call participants."
            )
        },
        404: {
            "description": (
                "Reported account or accessible call not found."
            )
        },
        422: {
            "description": (
                "Invalid request or self-reporting attempt."
            )
        },
        429: {
            "description": "Report submission rate limit exceeded.",
            "headers": {
                "Retry-After": {
                    "description": "Seconds until another attempt is allowed.",
                    "schema": {"type": "integer"},
                }
            },
        },
        503: {
            "description": (
                "Reporting service or rate limiter unavailable."
            )
        },
    },
)
def submit_report(
    payload: ReportCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    language: str = Depends(get_request_language),
) -> ReportCreateResponse:
    """Submit a report as the authenticated account."""

    try:
        report = create_report(
            db=db,
            reporter_id=current_user.id,
            payload=payload,
        )

        response = ReportCreateResponse(
            message=translate(
                "reports.created_success",
                language,
            ),
            data=ReportCreatedData(
                id=report.id,
                status=report.status,
                created_at=report.created_at,
            ),
        )

        db.commit()

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Report creation failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.create_failed",
        ) from exc

    return response


@router.get(
    "/my",
    response_model=ReportListResponse,
    summary="List My Reports",
    description=(
        "Returns only reports submitted by the "
        "authenticated account, newest first. "
        "Administrative notes and reviewer information "
        "are excluded. Results use page-based pagination."
    ),
    responses={
        200: {
            "description": "Reports retrieved successfully."
        },
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": "Account is inactive."
        },
        422: {
            "description": "Invalid pagination parameters."
        },
        503: {
            "description": "Reporting service unavailable."
        },
    },
)
def list_my_reports(
    page: int = Query(
        default=1,
        ge=1,
        description="One-based result page.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Number of reports per page.",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    language: str = Depends(get_request_language),
) -> ReportListResponse:
    """Retrieve reports submitted by the current account."""

    try:
        items, pagination = get_my_reports(
            db=db,
            reporter_id=current_user.id,
            page=page,
            limit=limit,
        )

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Report retrieval failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.retrieve_failed",
        ) from exc

    return ReportListResponse(
        message=translate(
            "reports.retrieved_success",
            language,
        ),
        data=items,
        pagination=pagination,
    )