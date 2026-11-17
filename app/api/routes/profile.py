from fastapi import APIRouter, Depends, HTTPException, status

from app.core.dependencies import get_authenticated_user
from app.models.user import User
from app.schemas.profile import ProfileResponse


router = APIRouter(prefix="/api/v1", tags=["Profile"])


@router.get("/profile", response_model=ProfileResponse)
def get_profile(
    current_user: User | None = Depends(get_authenticated_user),
) -> ProfileResponse:
    """Retrieve the authenticated user's basic profile details using a valid Bearer access token.

    Returns the user's ID, email, name, profile picture, account status, and
    account creation date.
    """

    if current_user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    if not current_user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This TalkBee account is inactive",
        )

    return ProfileResponse(
        data={
            "id": current_user.id,
            "email": current_user.email,
            "name": current_user.name,
            "profile_picture": current_user.profile_picture,
            "is_active": current_user.is_active,
            "created_at": current_user.created_at,
        }
    )
