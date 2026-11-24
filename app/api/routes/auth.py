
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.security import create_access_token, decode_refresh_token
from app.models.user import User
from app.schemas.refresh_token import RefreshTokenRequest, RefreshTokenResponse
from app.services.google_auth import verify_google_token
from app.services.google_user_service import (
    GoogleAccountConflictError,
    InactiveUserError,
    get_or_create_google_user,
)
from app.services.refresh_token_service import (
    register_refresh_token,
    revoke_refresh_token,
)


router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Authentication"],
)


class GoogleLoginRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"id_token": "<google_id_token>"}]})
    id_token: str = Field(description="Google ID token obtained by the client from Google Sign-In.")


@router.get(
    "/me", summary="Get Authenticated Account Summary",
    description="Returns a compact account summary for the user identified by the Bearer access token. The account must exist and be active.",
    responses={200:{"description":"Account summary returned.","content":{"application/json":{"schema":{"type":"object","properties":{"id":{"type":"string","format":"uuid"},"email":{"type":"string","format":"email"},"name":{"type":["string","null"]},"profile_picture":{"type":["string","null"]}}},"example":{"id":"33333333-3333-4333-8333-333333333333","email":"user@example.com","name":"Jordan","profile_picture":None}}}},401:{"description":"Missing, invalid, or expired access token."}},
)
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
    summary="Refresh Access and Refresh Tokens",
    description="Validates and revokes the supplied refresh token, then issues a replacement access and refresh token pair in one database transaction. Send the returned refresh token on the next refresh or logout request. This endpoint authenticates using the refresh-token body, not a Bearer access token.",
    responses={200:{"description":"A new token pair was issued."},401:{"description":"Refresh token is invalid, expired, revoked, or belongs to an inactive account."},500:{"description":"Token rotation could not be completed."}},
)
def refresh_access_token(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid, expired, or revoked refresh token",
    )

    try:
        user_id, token_id = decode_refresh_token(request.refresh_token)
    except jwt.InvalidTokenError:
        raise unauthorized

    user = db.get(User, user_id)

    if user is None or not user.is_active:
        raise unauthorized

    try:
        revoked = revoke_refresh_token(
            db,
            UUID(token_id),
            request.refresh_token,
        )

        if not revoked:
            db.rollback()
            raise unauthorized

        new_refresh_token = register_refresh_token(db, user_id)
        new_access_token = create_access_token(user_id)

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


@router.post(
    "/logout", summary="Revoke Refresh Token",
    description="Revokes the refresh token supplied in the request body. This endpoint does not require a Bearer access token; logout succeeds only for a valid, unrevoked refresh token.",
    responses={200:{"description":"Refresh token revoked.","content":{"application/json":{"schema":{"type":"object","properties":{"message":{"type":"string"}},"required":["message"]},"example":{"message":"Logged out successfully"}}}},401:{"description":"Refresh token is invalid, expired, or already revoked."},500:{"description":"Logout could not be completed."}},
)
def logout(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid, expired, or revoked refresh token",
    )

    try:
        user_id, token_id = decode_refresh_token(request.refresh_token)
    except jwt.InvalidTokenError:
        raise unauthorized

    try:
        revoked = revoke_refresh_token(
            db,
            UUID(token_id),
            request.refresh_token,
        )

        if not revoked:
            db.rollback()
            raise unauthorized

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


@router.post(
    "/google", status_code=status.HTTP_200_OK, summary="Sign In or Register with Google",
    description="Verifies a Google ID token, finds or creates the TalkBee account, and returns a Bearer access/refresh token pair. A new account returns HTTP 201; an existing account returns HTTP 200. No TalkBee Bearer token is required for this operation.",
    responses={
        200: {
            "description": "Existing account signed in.",
            "content": {"application/json": {"schema": {"type":"object", "properties":{"success":{"type":"boolean"},"message":{"type":"string"},"is_new_user":{"type":"boolean"},"user":{"type":"object"},"tokens":{"type":"object"}}}, "example": {
                "success": True, "message": "Login successful", "is_new_user": False,
                "user": {"id": "33333333-3333-4333-8333-333333333333", "google_id": "google-subject", "email": "user@example.com", "name": "Jordan", "profile_picture": None, "is_active": True},
                "tokens": {"access_token": "<access_token>", "refresh_token": "<refresh_token>", "token_type": "bearer", "expires_in": 900},
            }}},
        },
        201: {
            "description": "New account registered.",
            "content": {"application/json": {"schema": {"type":"object", "properties":{"success":{"type":"boolean"},"message":{"type":"string"},"is_new_user":{"type":"boolean"},"user":{"type":"object"},"tokens":{"type":"object"}}}, "example": {
                "success": True, "message": "Registration successful", "is_new_user": True,
                "user": {"id": "33333333-3333-4333-8333-333333333333", "google_id": "google-subject", "email": "user@example.com", "name": "Jordan", "profile_picture": None, "is_active": True},
                "tokens": {"access_token": "<access_token>", "refresh_token": "<refresh_token>", "token_type": "bearer", "expires_in": 900},
            }}},
        },
        403: {"description": "The TalkBee account is inactive."},
        409: {"description": "A conflicting account already uses the email."},
        422: {"description": "The request body is invalid."},
        500: {"description": "Google authentication could not be completed."},
    },
)
def google_login(
    request: GoogleLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
):
    google_user = verify_google_token(request.id_token)

    try:
        user, is_new_user = get_or_create_google_user(
            db,
            google_user,
        )

        access_token = create_access_token(user.id)
        refresh_token = register_refresh_token(db, user.id)

        db.commit()
        db.refresh(user)

    except GoogleAccountConflictError:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="An account with this email already exists",
        )

    except InactiveUserError:
        db.rollback()
        raise HTTPException(
            status_code=403,
            detail="This TalkBee account is inactive",
        )

    except Exception:
        db.rollback()
        raise HTTPException(
            status_code=500,
            detail="Unable to complete Google authentication",
        )

    if is_new_user:
        response.status_code = status.HTTP_201_CREATED

    return {
        "success": True,
        "message": (
            "Registration successful"
            if is_new_user
            else "Login successful"
        ),
        "is_new_user": is_new_user,
        "user": {
            "id": str(user.id),
            "google_id": user.google_id,
            "email": user.email,
            "name": user.name,
            "profile_picture": user.profile_picture,
            "is_active": user.is_active,
        },
        "tokens": {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "token_type": "bearer",
            "expires_in": 900,
        },
    }
