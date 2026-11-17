"""Pydantic schemas for support ticket endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.models.support_ticket import SupportTicketSubject


class SupportTicketCreate(BaseModel):
    """Validated request body for creating a support ticket."""

    subject: SupportTicketSubject
    message: str = Field(min_length=1, max_length=10000)

    @field_validator("message")
    @classmethod
    def message_must_not_be_blank(cls, value: str) -> str:
        """Reject whitespace-only messages and trim surrounding whitespace."""

        value = value.strip()
        if not value:
            raise ValueError("Message must not be blank")
        return value


class SupportTicketData(BaseModel):
    """Support ticket fields returned after creation."""

    id: UUID
    user_id: UUID
    subject: SupportTicketSubject
    message: str
    status: str
    created_at: datetime
    updated_at: datetime


class SupportTicketResponse(BaseModel):
    """Success envelope for support ticket creation."""

    success: bool = True
    message: str = "Support ticket created successfully"
    data: SupportTicketData


class SupportTicketListItem(BaseModel):
    """Ticket fields included in a user's ticket list."""

    id: UUID
    subject: SupportTicketSubject
    message: str
    status: str
    created_at: datetime
    updated_at: datetime


class SupportTicketPagination(BaseModel):
    """Pagination metadata for a support ticket list."""

    page: int
    limit: int
    total_count: int
    total_pages: int


class SupportTicketListResponse(BaseModel):
    """Success envelope for a paginated support ticket list."""

    success: bool = True
    message: str = "Support tickets retrieved successfully"
    data: list[SupportTicketListItem]
    pagination: SupportTicketPagination
