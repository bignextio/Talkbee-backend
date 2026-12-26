import logging

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.languages import active_language_codes, normalize_language_codes
from app.core.dependencies import get_authenticated_user, get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language, translate
from app.models.user import User
from app.models.host import Host
from app.models.user_profile import UserProfile
from app.services import profile_photo, r2_storage
from app.schemas.profile import (
    ProfileResponse,
    ProfileUpdate,
    UserProfileData,
    UserProfileResponse,
    UserProfileUpdate,
)


logger = logging.getLogger(__name__)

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


# --- Edit Profile: name, photo and languages ------------------------------------------

def _profile_data(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "name": user.name,
        "profile_picture": user.profile_picture,
        "is_active": user.is_active,
        "created_at": user.created_at,
        "languages": list(user.languages or []),
    }


def _host_of(db: Session, user: User) -> Host | None:
    return db.query(Host).filter(Host.user_id == user.id).one_or_none()


_EDIT_ERRORS = {
    401: {"description": "Missing or invalid Bearer access token."},
    403: {"description": "Account is inactive or suspended."},
}


@router.patch(
    "/profile",
    response_model=ProfileResponse,
    summary="Edit My Profile",
    description=(
        "Changes the name and/or spoken languages of the account identified by the Bearer access token; "
        "fields left out stay as they are. For a host, the name also becomes the host card's display name, "
        "and the languages show on the host card. Request body: `name` (1 to 40 characters) and/or "
        "`languages` (1 to 10 codes from GET /api/v1/languages)."
    ),
    responses={**_EDIT_ERRORS, 422: {"description": "Empty name, unknown language code or nothing to change."}},
)
def edit_profile(
    payload: ProfileUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProfileResponse:
    if payload.languages is not None:
        codes = normalize_language_codes(payload.languages)
        if not codes or active_language_codes(db, codes) != set(codes):
            raise HTTPException(status_code=422, detail="Choose languages from the list.")
        current_user.languages = codes
    if payload.name is not None:
        current_user.name = payload.name
        host = _host_of(db, current_user)
        if host is not None:
            host.display_name = payload.name
    db.commit()
    db.refresh(current_user)
    return ProfileResponse(message="Profile updated", data=_profile_data(current_user))


@router.post(
    "/profile/photo",
    response_model=ProfileResponse,
    summary="Upload My Profile Photo",
    description=(
        "Sets the profile photo of the account identified by the Bearer access token, and for a host the "
        "host card photo too. Request body: multipart form with one `photo` file, a JPEG of 64 to 4096 "
        "pixels per side, up to 2 MB. Metadata such as location is removed, the photo is stored in "
        "Cloudflare R2 under a new public URL, and the previous photo is deleted."
    ),
    responses={
        **_EDIT_ERRORS,
        413: {"description": "The photo is larger than allowed."},
        422: {"description": "Not a JPEG, damaged, or too small or large in pixels."},
        503: {"description": "Photo storage is not set up or not reachable; try again later."},
    },
)
def upload_profile_photo(
    photo: UploadFile = File(description="The new profile photo, a JPEG."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProfileResponse:
    if not settings.r2_configured:
        if settings.R2_BUCKET and settings.r2_public_base_problem:
            logger.warning("Profile photo uploads are off: %s", settings.r2_public_base_problem)
        raise HTTPException(status_code=503, detail="Photo uploads aren't available right now.")
    data = photo.file.read(settings.PROFILE_PHOTO_MAX_BYTES + 1)
    if len(data) > settings.PROFILE_PHOTO_MAX_BYTES:
        raise HTTPException(status_code=413, detail="That photo is too large. Choose a smaller one.")
    try:
        url = profile_photo.store(current_user.id, data)
    except profile_photo.InvalidPhoto as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except r2_storage.R2Unavailable as error:
        raise HTTPException(status_code=503, detail="The photo couldn't be saved. Try again.") from error
    previous = current_user.profile_picture
    current_user.profile_picture = url
    host = _host_of(db, current_user)
    previous_host = host.profile_picture if host else None
    if host is not None:
        host.profile_picture = url
    db.commit()
    db.refresh(current_user)
    for old in {previous, previous_host} - {url}:
        profile_photo.remove_old(current_user.id, old)
    return ProfileResponse(message="Photo updated", data=_profile_data(current_user))


@router.delete(
    "/profile/photo",
    response_model=ProfileResponse,
    summary="Remove My Profile Photo",
    description=(
        "Removes the profile photo of the account identified by the Bearer access token, and the host "
        "card photo when it is the same photo. A photo stored in R2 is deleted."
    ),
    responses=_EDIT_ERRORS,
)
def remove_profile_photo(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> ProfileResponse:
    previous = current_user.profile_picture
    current_user.profile_picture = None
    host = _host_of(db, current_user)
    if host is not None and host.profile_picture == previous:
        host.profile_picture = None
    db.commit()
    db.refresh(current_user)
    profile_photo.remove_old(current_user.id, previous)
    return ProfileResponse(message="Photo removed", data=_profile_data(current_user))
