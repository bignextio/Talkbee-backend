"""Administrator APIs for report review and moderation."""

import logging
from math import ceil
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_admin
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate

from app.models.user import User

from app.schemas.admin_report import (
    AdminReportFilters,
    AdminReportListResponse,
    AdminReportDetailResponse,
    AdminReportUpdate,
    AdminReportUpdateResponse,
)

from app.schemas.report_moderation import (
    ReportModerationRequest,
    ReportModerationResponse,
    ReportModerationHistoryResponse,
)

from app.schemas.user_report import ReportPagination

from app.services.admin_report_service import (
    get_admin_reports,
    get_admin_report_detail,
    update_admin_report,
)

from app.services.report_moderation_service import (
    moderate_report,
    get_report_moderation_history,
)


logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/api/v1/admin/reports",
    tags=["Admin Reports"],
    responses={
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": "Administrator access required."
        },
        503: {
            "description": "Reporting service unavailable."
        },
    },
)


# ---------------------------------------------------------
# List and filter reports
# ---------------------------------------------------------


@router.get(
    "",
    response_model=AdminReportListResponse,
    summary="List All Reports",
    description=(
        "Retrieve user and host reports with optional status, "
        "reason and reported account filters. "
        "Results are paginated and ordered newest first. "
        "Requires an administrator Bearer access token. "
        "Request body: None."
    ),
)
def list_admin_reports(
    filters: AdminReportFilters = Query(),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
    language: str = Depends(get_request_language),
) -> AdminReportListResponse:

    try:
        items, pagination = get_admin_reports(
            db=db,
            filters=filters,
        )

        return AdminReportListResponse(
            message=translate(
                "reports.admin_list_success",
                language,
            ),
            data=items,
            pagination=pagination,
        )

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Admin report listing failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.admin_retrieve_failed",
        ) from exc


# ---------------------------------------------------------
# Retrieve report details
# ---------------------------------------------------------


@router.get(
    "/{report_id}",
    response_model=AdminReportDetailResponse,
    summary="Get Report Details",
    description=(
        "Retrieve complete report details, including reporter "
        "information, reported account, description, "
        "administrator notes and review information. "
        "Requires an administrator Bearer access token. "
        "Request body: None."
    ),
    responses={
        404: {
            "description": "Report not found."
        },
    },
)
def retrieve_admin_report(
    report_id: Annotated[
        UUID,
        Path(description="UUID of the report to retrieve."),
    ],
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
    language: str = Depends(get_request_language),
) -> AdminReportDetailResponse:

    try:
        report = get_admin_report_detail(
            db=db,
            report_id=report_id,
        )

        return AdminReportDetailResponse(
            message=translate(
                "reports.admin_detail_success",
                language,
            ),
            data=report,
        )

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Admin report retrieval failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.admin_retrieve_failed",
        ) from exc


# ---------------------------------------------------------
# Update report status and administrator notes
# ---------------------------------------------------------


@router.patch(
    "/{report_id}",
    response_model=AdminReportUpdateResponse,
    summary="Update Report Review",
    description=(
        "Update report status and administrator notes. "
        "The reviewer identity is obtained from the "
        "authenticated administrator. "
        "This endpoint does not suspend or deactivate accounts. "
        "Requires an administrator Bearer access token. "
        "Request body: Report status, administrator notes, "
        "or both."
    ),
    responses={
        404: {
            "description": "Report not found."
        },
        409: {
            "description": "Invalid report status transition."
        },
    },
)
def review_admin_report(
    report_id: Annotated[
        UUID,
        Path(description="UUID of the report being reviewed."),
    ],
    payload: AdminReportUpdate,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
    language: str = Depends(get_request_language),
) -> AdminReportUpdateResponse:

    try:
        report = update_admin_report(
            db=db,
            report_id=report_id,
            reviewer_id=current_admin.id,
            payload=payload,
        )

        response = AdminReportUpdateResponse(
            message=translate(
                "reports.admin_update_success",
                language,
            ),
            data=report,
        )

        db.commit()

        return response

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Admin report update failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.admin_update_failed",
        ) from exc

    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Perform administrator moderation
# ---------------------------------------------------------


@router.post(
    "/{report_id}/moderate",
    response_model=ReportModerationResponse,
    summary="Perform Report Moderation",
    description=(
        "Perform an administrator moderation action: "
        "dismiss, warning, temporary suspension, "
        "permanent deactivation or close. "
        "The report must be under review. "
        "Temporary suspension requires a future expiry. "
        "Restrictive actions revoke refresh tokens and "
        "request termination of active calls. "
        "Every moderation action creates an audit record. "
        "Requires an administrator Bearer access token. "
        "Request body: Moderation action, reason and "
        "suspension expiry when applicable."
    ),
    responses={
        404: {
            "description": "Report or reported account not found."
        },
        409: {
            "description": "Moderation action conflicts with current state."
        },
        422: {
            "description": "Invalid moderation request."
        },
    },
)
def perform_report_moderation(
    report_id: Annotated[
        UUID,
        Path(description="UUID of the report being moderated."),
    ],
    payload: ReportModerationRequest,
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
    language: str = Depends(get_request_language),
) -> ReportModerationResponse:

    try:
        action = moderate_report(
            db=db,
            report_id=report_id,
            admin_id=current_admin.id,
            payload=payload,
        )

        response = ReportModerationResponse(
            message=translate(
                "reports.moderation_success",
                language,
            ),
            data=action,
        )

        db.commit()

        return response

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Report moderation failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.moderation_failed",
        ) from exc

    except Exception:
        db.rollback()
        raise


# ---------------------------------------------------------
# Retrieve moderation audit history
# ---------------------------------------------------------


@router.get(
    "/{report_id}/actions",
    response_model=ReportModerationHistoryResponse,
    summary="Get Report Moderation History",
    description=(
        "Retrieve historical moderation actions for a report. "
        "Includes administrator identity, action reason, "
        "previous and new report status, account restrictions "
        "and action timestamp. Results are paginated. "
        "Requires an administrator Bearer access token. "
        "Request body: None."
    ),
    responses={
        404: {
            "description": "Report not found."
        },
    },
)
def list_report_moderation_actions(
    report_id: Annotated[
        UUID,
        Path(description="UUID of the report whose audit history is requested."),
    ],
    page: int = Query(
        default=1,
        ge=1,
        description="One-based moderation history page.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Number of moderation audit records per page.",
    ),
    db: Session = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
    language: str = Depends(get_request_language),
) -> ReportModerationHistoryResponse:

    try:
        items, total_count = get_report_moderation_history(
            db=db,
            report_id=report_id,
            page=page,
            limit=limit,
        )

        pagination = ReportPagination(
            page=page,
            limit=limit,
            total_count=total_count,
            total_pages=ceil(total_count / limit),
        )

        return ReportModerationHistoryResponse(
            message=translate(
                "reports.moderation_history_success",
                language,
            ),
            data=items,
            pagination=pagination,
        )

    except LocalizedHTTPException:
        db.rollback()
        raise

    except SQLAlchemyError as exc:
        db.rollback()

        logger.error(
            "Moderation history retrieval failed: %s",
            type(exc).__name__,
        )

        raise LocalizedHTTPException(
            status_code=503,
            message_key="reports.admin_retrieve_failed",
        ) from exc