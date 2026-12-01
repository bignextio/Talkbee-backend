from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator


class HostRatingCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{
        "rating": 5, "review": "Excellent audio quality and a great experience.",
    }]})
    rating: int = Field(strict=True, ge=1, le=5, description="Integer star rating from 1 to 5.")
    review: str | None = Field(default=None, description="Optional written feedback. Whitespace is trimmed; blank feedback is stored as null.")

    @field_validator("review")
    @classmethod
    def normalize_review(cls, value):
        return value.strip() or None if value is not None else None


class HostRatingData(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    call_id: UUID
    host_id: UUID
    rating: int
    review: str | None
    created_at: datetime
    updated_at: datetime


class HostRatingResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "id": "11111111-1111-4111-8111-111111111111",
        "call_id": "22222222-2222-4222-8222-222222222222",
        "host_id": "33333333-3333-4333-8333-333333333333",
        "rating": 5, "review": "Excellent experience.",
        "created_at": "2026-12-01T10:30:00Z", "updated_at": "2026-12-01T10:30:00Z",
    }}]})
    success: bool = True
    data: HostRatingData


class HostRatingMetrics(BaseModel):
    average_rating: float = Field(default=0.0, description="Average of submitted ratings, rounded to two decimal places; zero without ratings.")
    total_ratings: int = Field(default=0, description="Number of submitted star ratings, including ratings without written feedback.")


class HostRatingReview(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    rating: int
    review: str | None
    created_at: datetime


class HostRatingSummaryData(HostRatingMetrics):
    host_id: UUID
    rating_distribution: dict[str, int]
    reviews: list[HostRatingReview]
    page: int
    limit: int
    total_pages: int


class HostRatingSummaryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "host_id": "33333333-3333-4333-8333-333333333333", "average_rating": 5.0,
        "total_ratings": 1, "rating_distribution": {"1": 0, "2": 0, "3": 0, "4": 0, "5": 1},
        "reviews": [{"rating": 5, "review": "Excellent experience.", "created_at": "2026-12-01T10:30:00Z"}],
        "page": 1, "limit": 20, "total_pages": 1,
    }}]})
    success: bool = True
    data: HostRatingSummaryData
