from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user, get_presence_service
from app.core.exceptions import LocalizedHTTPException
from app.core.languages import language_names
from app.models.host import Host
from app.models.user import User
from app.schemas.host import (
    HostCreate,
    HostUpdate,
    HostAvailabilityUpdate,
    HostResponse,
    HostPublicResponse,
    AvailableHostItem,
)
from app.services.host_availability_service import list_available_hosts
from app.services.host_rating_service import get_host_rating_summary
from app.schemas.host_rating import HostRatingSummaryResponse
from app.services.presence_service import PresenceService


router = APIRouter(
    prefix="/api/v1/hosts",
    tags=["Hosts"],
)


# =========================================================
# ENDPOINT 1: CREATE HOST PROFILE
# POST /api/v1/hosts/me
# =========================================================

@router.post(
    "/me",
    response_model=HostResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create My Host Profile",
    description="Creates one host profile for the authenticated user. New profiles begin offline; set host presence separately before receiving calls. Call prices are global (GET /api/v1/pricing); rate fields are ignored.",
    responses={
        201: {"description": "Host profile created."},
        401: {"description": "Authentication required."},
        409: {"description": "A host profile already exists or a database constraint was violated."},
        422: {"description": "Request validation failed."},
    },
)
def create_host(
    host_data: HostCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create one Host profile for the authenticated user."""

    existing_host = db.scalar(
        select(Host).where(Host.user_id == current_user.id)
    )

    if existing_host is not None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            message_key="host.profile_exists",
        )

    new_host = Host(
        user_id=current_user.id,
        display_name=host_data.display_name,
        profile_picture=host_data.profile_picture,
        audio_enabled=host_data.audio_enabled,
        video_enabled=host_data.video_enabled,
        is_active=False,
    )

    db.add(new_host)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise LocalizedHTTPException(
            status_code=status.HTTP_409_CONFLICT,
            message_key="host.creation_failed",
        )

    db.refresh(new_host)
    return new_host


# =========================================================
# ENDPOINT 2: GET MY HOST PROFILE
# GET /api/v1/hosts/me
# =========================================================

@router.get(
    "/me",
    response_model=HostResponse,
    summary="Get My Host Profile",
    description="Returns the host profile owned by the authenticated user, including media settings, the global per-minute rates, and database-managed active status.",
    responses={
        200: {"description": "Host profile returned."},
        401: {"description": "Authentication required."},
        404: {"description": "No host profile exists for this account."},
    },
)
def get_my_host(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve the authenticated user's Host profile."""

    host = db.scalar(
        select(Host).where(Host.user_id == current_user.id)
    )

    if host is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="host.profile_not_found",
        )

    return host


# =========================================================
# ENDPOINT 3: UPDATE HOST PROFILE
# PATCH /api/v1/hosts/me
# =========================================================

@router.patch(
    "/me",
    response_model=HostResponse,
    summary="Update My Host Profile",
    description="Updates only supplied profile and media fields for the authenticated host. An active host must retain at least one enabled media type. Rate fields are ignored: call prices are global.",
    responses={
        200: {"description": "Host profile updated."},
        401: {"description": "Authentication required."},
        404: {"description": "Host profile not found."},
        422: {"description": "A field is invalid or the active host would have no enabled media type."},
    },
)
def update_my_host(
    host_data: HostUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update the authenticated Host's profile details."""

    host = db.scalar(
        select(Host).where(Host.user_id == current_user.id)
    )

    if host is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="host.profile_not_found",
        )

    updates = host_data.model_dump(exclude_unset=True)
    # Prices are global now; older apps may still send these.
    updates.pop("audio_coins_per_minute", None)
    updates.pop("video_coins_per_minute", None)

    # Audio/video settings cannot be null.
    for field in ("audio_enabled", "video_enabled"):
        if field in updates and updates[field] is None:
            raise LocalizedHTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                message_key="validation.field_not_null",
                message_params={"field": field},
            )

    # Calculate the resulting media settings.
    audio_enabled = updates.get(
        "audio_enabled",
        host.audio_enabled,
    )

    video_enabled = updates.get(
        "video_enabled",
        host.video_enabled,
    )

    # An online Host must support audio or video.
    if host.is_active and not (
        audio_enabled or video_enabled
    ):
        raise LocalizedHTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message_key="host.media_required",
        )

    for field, value in updates.items():
        setattr(host, field, value)

    db.commit()
    db.refresh(host)

    return host


# =========================================================
# ENDPOINT 4: UPDATE HOST AVAILABILITY
# PATCH /api/v1/hosts/me/activation
# =========================================================

@router.patch(
    "/me/activation",
    response_model=HostResponse,
    summary="Set Host Profile Activation",
    description="Updates the host profile's PostgreSQL active flag. This profile-level approval/activation is separate from Redis WebSocket presence and the accepting-calls preference managed at PATCH /api/v1/hosts/me/availability.",
    responses={
        200: {"description": "Host status updated."},
        401: {"description": "Authentication required."},
        404: {"description": "Host profile not found."},
        422: {"description": "Cannot activate a host without an enabled media type."},
    },
)
def update_host_availability(
    availability: HostAvailabilityUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Set the authenticated Host online or offline."""

    host = db.scalar(
        select(Host).where(Host.user_id == current_user.id)
    )

    if host is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="host.profile_not_found",
        )

    if availability.is_active and not (
        host.audio_enabled or host.video_enabled
    ):
        raise LocalizedHTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            message_key="host.media_required_online",
        )

    host.is_active = availability.is_active

    db.commit()
    db.refresh(host)

    return host


# =========================================================
# ENDPOINT 5: LIST AVAILABLE HOSTS
# GET /api/v1/hosts/available
# =========================================================

@router.get(
    "/available",
    response_model=list[AvailableHostItem],
    summary="List Currently Available Hosts",
    description="Returns active host profiles whose current Redis presence is connected and accepting calls with no active reservation or call. With `include_unavailable=true` every connected host is returned instead, each with `availability` (available, in_call, busy, away, not_accepting); available hosts come first and offline hosts are never listed. PostgreSQL `hosts.is_active` provides profile activation, while Redis provides WebSocket presence, `accepting_calls`, and busy state. By default, missing, expired, offline, opted-out, away, and busy presence is excluded. The response remains a list; post-filter pagination totals are returned in `X-Total-Count`, `X-Total-Pages`, `X-Page`, `X-Limit`, `X-Has-Next`, and `X-Has-Previous` headers. Results are a point-in-time snapshot; GET does not reserve a host. Start Call performs a separate atomic Redis reservation and may return 409 if availability changed.",
    responses={
        200: {
            "description": "Array of available host profiles with pagination metadata headers.",
            "headers": {
                "X-Total-Count": {
                    "description": "Number of Redis-verified available hosts after filters.",
                    "schema": {"type": "integer"},
                },
                "X-Total-Pages": {
                    "description": "Total pages at the requested limit; zero when no hosts are available.",
                    "schema": {"type": "integer"},
                },
                "X-Page": {
                    "description": "One-based page derived from offset and limit.",
                    "schema": {"type": "integer"},
                },
                "X-Limit": {
                    "description": "Requested page size.",
                    "schema": {"type": "integer"},
                },
                "X-Has-Next": {
                    "description": "Whether another available-host page follows.",
                    "schema": {"type": "boolean"},
                },
                "X-Has-Previous": {
                    "description": "Whether an earlier page exists.",
                    "schema": {"type": "boolean"},
                },
                "X-Available-Count": {
                    "description": "How many of the listed hosts can be called right now.",
                    "schema": {"type": "integer"},
                },
            },
        },
        422: {
            "description": "Invalid filter, ordering, or pagination parameter."
        },
        503: {
            "description": "Redis availability could not be verified."
        },
    },
)
async def get_available_hosts(
    response: Response,
    audio_enabled: bool | None = Query(
        default=None,
        description="Filter by audio support when true or false; omit to include either.",
    ),
    video_enabled: bool | None = Query(
        default=None,
        description="Filter by video support when true or false; omit to include either.",
    ),
    sort_by: Literal["created_at", "display_name"] = Query(
        default="created_at",
        description="Field used to sort results.",
    ),
    order: Literal["asc", "desc"] = Query(
        default="desc",
        description="Sort direction.",
    ),
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of profiles to return (1–100).",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of matching profiles to skip.",
    ),
    include_unavailable: bool = Query(
        default=False,
        description="When true, also list connected hosts who are on a call, being rung, away or not taking calls, each with its `availability`. Offline hosts are never listed.",
    ),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
):
    """List hosts only when PostgreSQL and current Redis presence both allow calls."""

    result = await list_available_hosts(
        db,
        presence,
        audio_enabled=audio_enabled,
        video_enabled=video_enabled,
        sort_by=sort_by,
        order=order,
        limit=limit,
        offset=offset,
        include_unavailable=include_unavailable,
    )

    response.headers["X-Available-Count"] = str(result["available_total"])
    response.headers["X-Total-Count"] = str(
        result["pagination"]["total"]
    )
    response.headers["X-Total-Pages"] = str(
        result["pagination"]["total_pages"]
    )
    response.headers["X-Page"] = str(
        result["pagination"]["page"]
    )
    response.headers["X-Limit"] = str(limit)
    response.headers["X-Has-Next"] = str(
        result["pagination"]["has_next"]
    ).lower()
    response.headers["X-Has-Previous"] = str(
        result["pagination"]["has_previous"]
    ).lower()

    return result["items"]


# =========================================================
# ENDPOINT 6: GET PUBLIC HOST PROFILE
# GET /api/v1/hosts/{host_id}
# =========================================================

@router.get(
    "/{host_id}/ratings", response_model=HostRatingSummaryResponse,
    summary="Get Public Host Ratings",
    description="Returns database-calculated average stars, total ratings, all five distribution buckets and paginated recent ratings/reviews for a host. No authentication is required, and no reviewer user IDs, call IDs, emails or profile details are exposed. Rating-only entries have a null review.",
    responses={404: {"description": "Host profile not found."}, 422: {"description": "Invalid host UUID or pagination."}},
)
def get_host_ratings(
    host_id: UUID = Path(description="UUID of the host whose ratings to retrieve."),
    page: int = Query(1, ge=1, description="One-based page of recent reviews."),
    limit: int = Query(20, ge=1, le=100, description="Number of recent ratings per page, from 1 to 100."),
    db: Session = Depends(get_db),
):
    return get_host_rating_summary(db, host_id, page=page, limit=limit)

@router.get(
    "/{host_id}",
    response_model=HostPublicResponse,
    summary="Get Public Host Profile",
    description="Returns public profile and media/rate fields for the specified host profile. This route is public and does not expose the owning user UUID.",
    responses={
        200: {"description": "Public host profile returned."},
        404: {"description": "Host profile not found."},
        422: {"description": "Host ID is not a UUID."},
    },
)
def get_host_by_id(
    host_id: UUID = Path(
        description="UUID of the host profile to retrieve."
    ),
    db: Session = Depends(get_db),
):
    """Retrieve public details for a Host by its ID."""

    host = db.scalar(
        select(Host)
        .join(User, User.id == Host.user_id)
        .where(
            Host.id == host_id,
            User.is_deletion_requested.is_(False),
            User.deleted_at.is_(None),
        )
    )

    if host is None:
        raise LocalizedHTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            message_key="host.not_found",
        )

    public = HostPublicResponse.model_validate(host)
    public.languages = language_names(db, {host.id: host.user.languages})[host.id]
    return public
