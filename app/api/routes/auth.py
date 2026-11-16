from fastapi import APIRouter, Depends

from app.core.dependencies import get_current_user
from app.models.user import User

import jwt
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import create_access_token, decode_refresh_token
from app.models.refresh_token import RefreshToken
from app.schemas.refresh_token import RefreshTokenRequest, RefreshTokenResponse
from app.services.refresh_token_service import (
    register_refresh_token,
    revoke_refresh_token,
)

router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Authentication"],
)


@router.get("/me")
def get_my_profile(
    current_user: User = Depends(get_current_user),
):
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "name": current_user.name,
        "profile_picture": current_user.profile_picture,
    }

@router.post(
    "/refresh",
    response_model=RefreshTokenResponse,
)
def refresh_access_token(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid, expired, or revoked refresh token",
    )

    # Step 1: Validate the refresh JWT
    try:
        user_id, token_id = decode_refresh_token(request.refresh_token)
    except jwt.InvalidTokenError:
        raise unauthorized

    # Step 2: Check that the user is active
    user = db.get(User, user_id)

    if user is None or not user.is_active:
        raise unauthorized

    # Step 3: Revoke the old token
    try:
        revoked = revoke_refresh_token(
            db,
            UUID(token_id),
            request.refresh_token,
        )

        if not revoked:
            db.rollback()
            raise unauthorized

        # Step 4: Register a replacement refresh token
        new_refresh_token = register_refresh_token(db, user_id)

        # Step 5: Generate a new access token
        new_access_token = create_access_token(user_id)

        # Step 6: Save both database changes together
        db.commit()

    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to refresh authentication",
        )

    return RefreshTokenResponse(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        token_type="bearer",
    )
@router.post("/logout")
def logout(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid, expired, or revoked refresh token",
    )

    # Step 1: Validate the refresh JWT
    try:
        user_id, token_id = decode_refresh_token(request.refresh_token)
    except jwt.InvalidTokenError:
        raise unauthorized

    # Step 2: Revoke the refresh token
    try:
        revoked = revoke_refresh_token(
            db,
            UUID(token_id),
            request.refresh_token,
        )

        if not revoked:
            db.rollback()
            raise unauthorized

        # Step 3: Save revocation to PostgreSQL
        db.commit()

    except HTTPException:
        raise
    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to logout",
        )

    return {
        "message": "Logged out successfully"
    }
