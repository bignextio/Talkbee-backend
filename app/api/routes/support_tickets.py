"""Authenticated support ticket endpoints."""

from math import ceil

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_authenticated_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.support_ticket import SupportTicket
from app.models.user import User
from app.schemas.support_ticket import (
    SupportTicketCreate,
    SupportTicketListItem,
    SupportTicketListResponse,
    SupportTicketPagination,
    SupportTicketResponse,
)


router = APIRouter(
    prefix="/api/v1/support/tickets",
    tags=["Support"],
)


@router.get(
    "",
    response_model=SupportTicketListResponse,
    summary="List My Support Tickets",
    description="Returns only support tickets owned by the authenticated active user, newest first. Results use page-based pagination. Authentication uses a Bearer access token.",
    responses={
        200: {
            "description": "Ticket page and pagination metadata returned."
        },
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": "Account is inactive."
        },
        404: {
            "description": "User associated with the token was not found."
        },
        500: {
            "description": "Tickets could not be retrieved."
        },
    },
)
def list_support_tickets(
    page: int = Query(
        default=1,
        ge=1,
        description="One-based result page.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Number of tickets per page (1–100).",
    ),
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_authenticated_user),
    language: str = Depends(get_request_language),
) -> SupportTicketListResponse:
    """List the authenticated user's support tickets, newest first."""

    if current_user is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="common.user_not_found",
        )

    if not current_user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_inactive",
        )

    try:
        user_ticket_filter = (
            SupportTicket.user_id == current_user.id
        )

        total_count = (
            db.query(func.count(SupportTicket.id))
            .filter(user_ticket_filter)
            .scalar()
            or 0
        )

        tickets = (
            db.query(SupportTicket)
            .filter(user_ticket_filter)
            .order_by(SupportTicket.created_at.desc())
            .offset((page - 1) * limit)
            .limit(limit)
            .all()
        )

    except SQLAlchemyError as exc:
        raise LocalizedHTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            message_key="support.retrieve_failed",
        ) from exc

    return SupportTicketListResponse(
        message=translate(
            "support.retrieved_success",
            language,
        ),
        data=[
            SupportTicketListItem(
                id=ticket.id,
                subject=ticket.subject,
                message=ticket.message,
                status=ticket.status,
                created_at=ticket.created_at,
                updated_at=ticket.updated_at,
            )
            for ticket in tickets
        ],
        pagination=SupportTicketPagination(
            page=page,
            limit=limit,
            total_count=total_count,
            total_pages=ceil(total_count / limit),
        ),
    )


@router.post(
    "",
    response_model=SupportTicketResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Support Ticket",
    description="Creates a support ticket for the authenticated active user. The subject must be a supported ticket subject; the message is trimmed and must contain 1–10,000 non-whitespace characters.",
    responses={
        201: {
            "description": "Ticket created."
        },
        401: {
            "description": "Authentication required."
        },
        403: {
            "description": "Account is inactive."
        },
        404: {
            "description": "User associated with the token was not found."
        },
        422: {
            "description": "Subject or message validation failed."
        },
        500: {
            "description": "Ticket could not be created."
        },
    },
)
def create_support_ticket(
    request: SupportTicketCreate,
    db: Session = Depends(get_db),
    current_user: User | None = Depends(get_authenticated_user),
    language: str = Depends(get_request_language),
) -> SupportTicketResponse:
    """Create a support ticket for the authenticated user."""

    if current_user is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="common.user_not_found",
        )

    if not current_user.is_active:
        raise LocalizedHTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            message_key="auth.account_inactive",
        )

    ticket = SupportTicket(
        user_id=current_user.id,
        subject=request.subject,
        message=request.message,
    )

    try:
        db.add(ticket)
        db.commit()
        db.refresh(ticket)

    except SQLAlchemyError as exc:
        db.rollback()

        raise LocalizedHTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            message_key="support.create_failed",
        ) from exc

    return SupportTicketResponse(
        message=translate(
            "support.created_success",
            language,
        ),
        data={
            "id": ticket.id,
            "user_id": ticket.user_id,
            "subject": ticket.subject,
            "message": ticket.message,
            "status": ticket.status,
            "created_at": ticket.created_at,
            "updated_at": ticket.updated_at,
        },
    )