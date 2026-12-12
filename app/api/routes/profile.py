from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_authenticated_user, get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.models.user_profile import UserProfile
from app.schemas.profile import (
    ProfileResponse,
    UserProfileData,
    UserProfileResponse,
    UserProfileUpdate,
)


router = APIRouter(prefix="/api/v1", tags=["Profile"])


@router.get(
    "/profile",
    response_model=ProfileResponse,
    summary="Get User Profile",
    description=(
        "Returns the basic profile for the account identified by the Bearer "
        "access token, including nullable name and image fields. "
        "The endpoint checks that the account is active."
    ),
    responses={
        200: {"description": "Profile returned."},
        401: {"description": "Missing or invalid Bearer access token."},
        403: {"description": "Account is inactive."},
        404: {"description": "No user matches the valid token subject."},
    },
)
def get_profile(
    current_user: User | None = Depends(get_authenticated_user),
    language: str = Depends(get_request_language),
) -> ProfileResponse:
    """Retrieve the authenticated user's basic account profile."""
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

    return ProfileResponse(
        message=translate("profile.retrieved_success", language),
        data={
            "id": current_user.id,
            "email": current_user.email,
            "name": current_user.name,
            "profile_picture": current_user.profile_picture,
            "is_active": current_user.is_active,
            "created_at": current_user.created_at,
            "languages": list(current_user.languages or []),
        },
    )


def _profile_response(user: User, profile: UserProfile) -> UserProfileResponse:
    return UserProfileResponse(
        data=UserProfileData(
            user_id=user.id,
            full_name=user.name,
            username=profile.username,
            profile_photo=user.profile_picture,
            date_of_birth=profile.date_of_birth,
            gender=profile.gender,
            bio=profile.bio,
            created_at=profile.created_at,
            updated_at=profile.updated_at,
        )
    )


@router.get(
    "/users/me/profile",
    response_model=UserProfileResponse,
    summary="Get My Profile",
    responses={404: {"description": "Profile has not been created."}},
)
def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    profile = db.get(UserProfile, current_user.id)
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Profile has not been created.",
        )

    return _profile_response(current_user, profile)


@router.put(
    "/users/me/profile",
    response_model=UserProfileResponse,
    summary="Create or Update My Profile",
    description="Replaces the current profile. Omitted optional fields are cleared.",
    responses={409: {"description": "Username is already taken."}},
)
def update_my_profile(
    payload: UserProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    values = payload.model_dump(exclude={"full_name", "profile_photo"})
    insert_profile = insert(UserProfile).values(
        user_id=current_user.id,
        **values,
    )
    statement = insert_profile.on_conflict_do_update(
        index_elements=[UserProfile.user_id],
        set_={**values, "updated_at": func.now()},
    ).returning(UserProfile)

    try:
        profile = db.scalars(statement).one()
        current_user.name = payload.full_name
        current_user.profile_picture = payload.profile_photo
        response = _profile_response(current_user, profile)
        db.commit()
    except IntegrityError as exc:
        constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
        db.rollback()
        if constraint == "uq_user_profiles_username":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Username is already taken.",
            ) from exc
        raise

    return response