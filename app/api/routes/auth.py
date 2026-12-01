
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import get_request_language, translate
from app.core.security import (
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
    create_access_token,
    decode_refresh_token,
)
from app.models.user import User
from app.schemas.refresh_token import RefreshTokenRequest, RefreshTokenResponse
from app.services.google_auth import verify_google_token
from app.services.google_user_service import (
    GoogleAccountConflictError,
    InactiveUserError,
    get_or_create_google_user,
)
from app.services.referral_service import (
    InvalidReferralCodeError,
    SelfReferralError,
    ReferralAlreadyClaimedError,
    ReferralEligibilityError,
    claim_referral,
    get_or_create_referral_code,
)
from app.services.refresh_token_service import (
    register_refresh_token,
    revoke_refresh_token,
)


router = APIRouter(
    prefix="/api/v1/auth",
    tags=["Authentication"],
)


SUPPORTED_LANGUAGES = {"en", "ml", "kn", "hi", "ta", "te"}


# --------------------------------------------------
# REQUEST SCHEMAS
# --------------------------------------------------

class GoogleLoginRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"id_token": "<google_id_token>"},
                {
                    "id_token": "<google_id_token>",
                    "referral_code": "TB8K4M2XP",
                }
            ]
        }
    )

    id_token: str = Field(
        description="Google ID token obtained by the client from Google Sign-In."
    )


    referral_code: str | None = Field(
        default=None,
        min_length=9,
        max_length=9,
        pattern=r"^TB[ABCDEFGHJKLMNPQRSTUVWXYZ23456789]{7}$",
        description="Optional referral code for new user registration.",
    )

    @field_validator("referral_code", mode="before")
    @classmethod
    def normalize_referral_code(cls, value):
        if isinstance(value, str):
            return value.strip().upper()

        return value


class UpdateLanguageRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"preferred_language": "ml"}
            ]
        }
    )

    preferred_language: str = Field(
        description=(
            "Preferred language code. Supported values: "
            "en, ml, kn, hi, ta, te."
        )
    )
# --------------------------------------------------
# GET CURRENT USER PROFILE
# --------------------------------------------------

@router.get(
    "/me",
    summary="Get Authenticated Account Summary",
    description=(
        "Returns a compact account summary for the user "
        "identified by the Bearer access token. "
        "The account must exist and be active."
    ),
    responses={
        200: {
            "description": "Account summary returned.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "id": {
                                "type": "string",
                                "format": "uuid",
                            },
                            "email": {
                                "type": "string",
                                "format": "email",
                            },
                            "name": {
                                "type": ["string", "null"],
                            },
                            "profile_picture": {
                                "type": ["string", "null"],
                            },
                            "preferred_language": {
                                "type": "string",
                                "enum": [
                                    "en",
                                    "ml",
                                    "kn",
                                    "hi",
                                    "ta",
                                    "te",
                                ],
                            },
                        },
                    },
                    "example": {
                        "id": "33333333-3333-4333-8333-333333333333",
                        "email": "user@example.com",
                        "name": "Jordan",
                        "profile_picture": None,
                        "preferred_language": "en",
                    },
                },
            },
        },
        401: {
            "description": "Missing, invalid, or expired access token."
        },
    },
)
def get_my_profile(
    current_user: User = Depends(get_current_user),
):
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "name": current_user.name,
        "profile_picture": current_user.profile_picture,
        "preferred_language": current_user.preferred_language,
    }


# --------------------------------------------------
# UPDATE USER PREFERRED LANGUAGE
# BIGNEXT-40
# --------------------------------------------------

@router.patch(
    "/me/language",
    summary="Update Preferred Language",
    description=(
        "Updates the preferred language of the authenticated user "
        "identified by the Bearer access token. "
        "Request body: preferred_language must contain a supported "
        "language code. The selected language is stored in PostgreSQL. "
        "Response messages are localized using the Accept-Language header."
    ),
    responses={
        200: {
            "description": "Preferred language updated successfully.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "message": {
                                "type": "string",
                                "description": "Localized success message.",
                            },
                            "preferred_language": {
                                "type": "string",
                                "enum": ["en", "ml", "kn", "hi", "ta", "te"],
                            },
                        },
                        "required": [
                            "message",
                            "preferred_language",
                        ],
                    },
                    "example": {
                        "message": "Preferred language updated successfully",
                        "preferred_language": "ml",
                    },
                }
            },
        },
        401: {
            "description": "Invalid or expired authentication credentials."
        },
        422: {
            "description": "Unsupported language or invalid request body."
        },
        500: {
            "description": "Failed to update the preferred language."
        },
    },
)
def update_my_language(
    request: UpdateLanguageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    if request.preferred_language not in SUPPORTED_LANGUAGES:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=translate(
                "auth.unsupported_language",
                language,
            ),
        )

    try:
        current_user.preferred_language = request.preferred_language

        db.add(current_user)
        db.commit()
        db.refresh(current_user)

    except Exception:
        db.rollback()

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=translate(
                "common.internal_error",
                language,
            ),
        )

    return {
        "message": translate(
            "auth.language_updated",
            language,
        ),
        "preferred_language": current_user.preferred_language,
    }


# --------------------------------------------------
# REFRESH ACCESS TOKEN
# --------------------------------------------------

@router.post(
    "/refresh",
    response_model=RefreshTokenResponse,
    summary="Refresh Access and Refresh Tokens",
    description=(
        "Validates and revokes the supplied refresh token, "
        "then issues a replacement access and refresh token "
        "pair in one database transaction. Send the returned "
        "refresh token on the next refresh or logout request. "
        "This endpoint authenticates using the refresh-token "
        "body, not a Bearer access token."
    ),
    responses={
        200: {
            "description": "A new token pair was issued."
        },
        401: {
            "description": (
                "Refresh token is invalid, expired, revoked, "
                "or belongs to an inactive account."
            )
        },
        500: {
            "description": "Token rotation could not be completed."
        },
    },
)
def refresh_access_token(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=translate(
            "auth.invalid_refresh_token",
            language,
        ),
    )

    try:
        user_id, token_id = decode_refresh_token(
            request.refresh_token
        )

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

        new_refresh_token = register_refresh_token(
            db,
            user_id,
        )

        new_access_token = create_access_token(
            user_id
        )

        db.commit()

    except HTTPException:
        raise

    except Exception:
        db.rollback()

        raise HTTPException(
            status_code=500,
            detail=translate(
                "auth.refresh_failed",
                language,
            ),
        )

    return RefreshTokenResponse(
        access_token=new_access_token,
        refresh_token=new_refresh_token,
        token_type="bearer",
    )


# --------------------------------------------------
# LOGOUT
# --------------------------------------------------

@router.post(
    "/logout",
    summary="Revoke Refresh Token",
    description=(
        "Revokes the refresh token supplied in the request body. "
        "This endpoint does not require a Bearer access token; "
        "logout succeeds only for a valid, unrevoked refresh token."
    ),
    responses={
        200: {
            "description": "Refresh token revoked.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "message": {
                                "type": "string"
                            },
                        },
                        "required": ["message"],
                    },
                    "example": {
                        "message": "Logged out successfully"
                    },
                },
            },
        },
        401: {
            "description": (
                "Refresh token is invalid, expired, "
                "or already revoked."
            )
        },
        500: {
            "description": "Logout could not be completed."
        },
    },
)
def logout(
    request: RefreshTokenRequest,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    unauthorized = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=translate(
            "auth.invalid_refresh_token",
            language,
        ),
    )

    try:
        user_id, token_id = decode_refresh_token(
            request.refresh_token
        )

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
            detail=translate(
                "auth.logout_failed",
                language,
            ),
        )

    return {
        "message": translate(
            "auth.logout_success",
            language,
        )
    }


# --------------------------------------------------
# GOOGLE LOGIN / REGISTRATION
# --------------------------------------------------

@router.post(
    "/google",
    status_code=status.HTTP_200_OK,
    summary="Sign In or Register with Google",
    description=(
        "Verifies a Google ID token, finds or creates the "
        "TalkBee account, and returns a Bearer access/refresh "
        "token pair. A new account returns HTTP 201; "
        "an existing account returns HTTP 200. "
        "No TalkBee Bearer token is required for this operation."
    ),
    responses={
        200: {
            "description": "Existing account signed in.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "success": {
                                "type": "boolean"
                            },
                            "message": {
                                "type": "string"
                            },
                            "is_new_user": {
                                "type": "boolean"
                            },
                            "user": {
                                "type": "object"
                            },
                            "tokens": {
                                "type": "object"
                            },
                        },
                    },
                    "example": {
                        "success": True,
                        "message": "Login successful",
                        "is_new_user": False,
                        "user": {
                            "id": "33333333-3333-4333-8333-333333333333",
                            "google_id": "google-subject",
                            "email": "user@example.com",
                            "name": "Jordan",
                            "profile_picture": None,
                            "is_active": True,
                        },
                        "tokens": {
                            "access_token": "<access_token>",
                            "refresh_token": "<refresh_token>",
                            "token_type": "bearer",
                            "expires_in": JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                        },
                    },
                },
            },
        },
        201: {
            "description": "New account registered.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "success": {
                                "type": "boolean"
                            },
                            "message": {
                                "type": "string"
                            },
                            "is_new_user": {
                                "type": "boolean"
                            },
                            "user": {
                                "type": "object"
                            },
                            "tokens": {
                                "type": "object"
                            },
                        },
                    },
                    "example": {
                        "success": True,
                        "message": "Registration successful",
                        "is_new_user": True,
                        "user": {
                            "id": "33333333-3333-4333-8333-333333333333",
                            "google_id": "google-subject",
                            "email": "user@example.com",
                            "name": "Jordan",
                            "profile_picture": None,
                            "is_active": True,
                        },
                        "tokens": {
                            "access_token": "<access_token>",
                            "refresh_token": "<refresh_token>",
                            "token_type": "bearer",
                            "expires_in": JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                        },
                    },
                },
            },
        },
        400: {
            "description": "Invalid referral code or self-referral."
        },
        403: {
            "description": (
                "The TalkBee account is inactive or "
                "the user is not eligible to claim a referral."
            )
        },
        409: {
            "description": (
                "A conflicting account already uses the email "
                "or a referral has already been claimed."
            )
        },
        422: {
            "description": "The request body is invalid."
        },
        500: {
            "description": "Google authentication could not be completed."
        },
    },
)
def google_login(
    request: GoogleLoginRequest,
    response: Response,
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    google_user = verify_google_token(
        request.id_token
    )

    try:
        user, is_new_user = get_or_create_google_user(
            db,
            google_user,
        )

        # BIGNEXT-52: Referral registration integration
        if request.referral_code is not None:
            claim_referral(
                db,
                user.id,
                request.referral_code,
                is_new_user=is_new_user,
            )

        if is_new_user:
            get_or_create_referral_code(
                db,
                user.id,
            )

        access_token = create_access_token(
            user.id
        )

        refresh_token = register_refresh_token(
            db,
            user.id,
        )

        db.commit()
        db.refresh(user)

    except GoogleAccountConflictError:
        db.rollback()

        raise HTTPException(
            status_code=409,
            detail=translate(
                "auth.account_exists",
                language,
            ),
        )

    except InactiveUserError:
        db.rollback()

        raise HTTPException(
            status_code=403,
            detail=translate(
                "auth.account_inactive",
                language,
            ),
        )

    except InvalidReferralCodeError:
        db.rollback()

        raise HTTPException(
            status_code=400,
            detail=translate(
                "referral.claim_invalid_code",
                language,
            ),
        )

    except SelfReferralError:
        db.rollback()

        raise HTTPException(
            status_code=400,
            detail=translate(
                "referral.claim_self_referral",
                language,
            ),
        )

    except ReferralAlreadyClaimedError:
        db.rollback()

        raise HTTPException(
            status_code=409,
            detail=translate(
                "referral.claim_already_claimed",
                language,
            ),
        )

    except ReferralEligibilityError:
        db.rollback()

        raise HTTPException(
            status_code=403,
            detail=translate(
                "referral.claim_not_eligible",
                language,
            ),
        )
    except Exception:
        db.rollback()

        raise HTTPException(
            status_code=500,
            detail=translate(
                "auth.google_auth_failed",
                language,
            ),
        )

    if is_new_user:
        response.status_code = status.HTTP_201_CREATED

    message_key = (
        "auth.registration_success"
        if is_new_user
        else "auth.login_success"
    )

    return {
        "success": True,
        "message": translate(
            message_key,
            language,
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
            "expires_in": JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        },
    }
