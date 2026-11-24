from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.host import Host
from app.models.user import User
from app.schemas.host import (
    HostCreate,
    HostUpdate,
    HostAvailabilityUpdate,
    HostResponse,
    HostPublicResponse,
)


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
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Host profile already exists",
        )

    new_host = Host(
        user_id=current_user.id,
        display_name=host_data.display_name,
        profile_picture=host_data.profile_picture,
        audio_enabled=host_data.audio_enabled,
        video_enabled=host_data.video_enabled,
        audio_coins_per_minute=host_data.audio_coins_per_minute,
        video_coins_per_minute=host_data.video_coins_per_minute,
        is_active=False,
    )

    db.add(new_host)

    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Unable to create Host profile due to a database constraint",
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
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Host profile not found",
        )

    return host


# =========================================================
# ENDPOINT 3: UPDATE HOST PROFILE
# PATCH /api/v1/hosts/me
# =========================================================

@router.patch(
    "/me",
    response_model=HostResponse,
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
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Host profile not found",
        )

    updates = host_data.model_dump(exclude_unset=True)

    # Audio/video settings cannot be null.
    for field in ("audio_enabled", "video_enabled"):
        if field in updates and updates[field] is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"{field} cannot be null",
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
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "An active Host must have audio or video enabled"
            ),
        )

    for field, value in updates.items():
        setattr(host, field, value)

    db.commit()
    db.refresh(host)

    return host


# =========================================================
# ENDPOINT 4: UPDATE HOST AVAILABILITY
# PATCH /api/v1/hosts/me/availability
# =========================================================

@router.patch(
    "/me/availability",
    response_model=HostResponse,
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
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Host profile not found",
        )

    if availability.is_active and not (
        host.audio_enabled or host.video_enabled
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=(
                "Enable audio or video before going online"
            ),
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
    response_model=list[HostPublicResponse],
)
def get_available_hosts(
    audio_enabled: bool | None = None,
    video_enabled: bool | None = None,
    sort_by: Literal["created_at", "display_name"] = "created_at",
    order: Literal["asc", "desc"] = "desc",
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    """List online Hosts with filtering, sorting and pagination."""

    query = select(Host).where(
        Host.is_active.is_(True)
    )

    # Optional media filters
    if audio_enabled is not None:
        query = query.where(
            Host.audio_enabled == audio_enabled
        )

    if video_enabled is not None:
        query = query.where(
            Host.video_enabled == video_enabled
        )

    # Allowlisted sorting fields
    sort_columns = {
        "created_at": Host.created_at,
        "display_name": Host.display_name,
    }

    sort_column = sort_columns[sort_by]

    if order == "asc":
        query = query.order_by(
            sort_column.asc(),
            Host.id.asc(),
        )
    else:
        query = query.order_by(
            sort_column.desc(),
            Host.id.asc(),
        )

    query = query.offset(offset).limit(limit)

    return db.scalars(query).all()


# =========================================================
# ENDPOINT 6: GET PUBLIC HOST PROFILE
# GET /api/v1/hosts/{host_id}
# =========================================================

@router.get(
    "/{host_id}",
    response_model=HostPublicResponse,
)
def get_host_by_id(
    host_id: UUID,
    db: Session = Depends(get_db),
):
    """Retrieve public details for a Host by its ID."""

    host = db.get(Host, host_id)

    if host is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Host not found",
        )

    return host
