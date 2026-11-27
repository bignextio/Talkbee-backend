"""Pydantic schemas for support ticket endpoints."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.support_ticket import SupportTicketSubject


class SupportTicketCreate(BaseModel):
    """Validated request body for creating a support ticket."""

    model_config = ConfigDict(json_schema_extra={"examples": [{"subject": "call", "message": "I cannot join an audio call."}]})
    subject: SupportTicketSubject = Field(description="Category of the support request.")
    message: str = Field(min_length=1, max_length=10000, description="Description of the issue. Leading/trailing whitespace is removed and blank-only messages are rejected.")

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

    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Support ticket created successfully", "data": {"id": "55555555-5555-4555-8555-555555555555", "user_id": "33333333-3333-4333-8333-333333333333", "subject": "call", "message": "I cannot join an audio call.", "status": "open", "created_at": "2026-11-18T10:30:00Z", "updated_at": "2026-11-18T10:30:00Z"}}]})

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

    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "message": "Support tickets retrieved successfully", "data": [], "pagination": {"page": 1, "limit": 20, "total_count": 0, "total_pages": 0}}]})

    success: bool = True
    message: str = "Support tickets retrieved successfully"
    data: list[SupportTicketListItem]
    pagination: SupportTicketPagination
