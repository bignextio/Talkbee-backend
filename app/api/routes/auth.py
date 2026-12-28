
from datetime import datetime, timezone
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from app.core.exceptions import LocalizedHTTPException

from app.core.account_status import is_account_access_allowed
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import get_request_language, translate
from app.core.security import (
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES,
    create_access_token,
    decode_refresh_token,
)
from app.models.user import User
from app.models.wallet import Wallet
from app.models.host import Host
from app.schemas.account import AccountResponse, AccountHost
from app.schemas.referral import ReferralCodeRequest
from app.core.client_ip import client_ip
from app.core.config import settings as app_settings
from app.services import marketing_campaign_service
from app.services.referral_service import attribute_signup, claim_referral
from app.services.registration_bonus_service import (
    process_registration_bonus,
    record_signup_attribution,
)
from app.schemas.refresh_token import RefreshTokenRequest, RefreshTokenResponse
from app.services.google_auth import verify_google_token
from app.services.google_user_service import (
    GoogleAccountConflictError,
    InactiveUserError,
    SuspendedUserError,
    PendingAccountDeletionError,
    AccountRecoveryPeriodExpiredError,
    DeletedUserError,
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


SUPPORTED_LANGUAGES = {"en", "ml", "kn", "hi", "ta", "te"}


# --------------------------------------------------
# REQUEST SCHEMAS
# --------------------------------------------------

class GoogleLoginRequest(BaseModel):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {"id_token": "<google_id_token>"},
                {"id_token": "<google_id_token>", "campaign_code": "TEA2027", "app_version": "1.4.0"},
                {"id_token": "<google_id_token>", "install_referral_code": "A1B2C3D4E5", "app_version": "1.4.0"},
            ]
        }
    )

    id_token: str = Field(
        description="Google ID token obtained by the client from Google Sign-In."
    )
    referral_code: str | None = Field(default=None, description="Optional referral code, attributed only when creating a new account. Existing accounts cannot claim at login.")
    campaign_code: str | None = Field(
        default=None, max_length=200,
        description=(
            "Optional marketing campaign code from the Play install referrer (utm_campaign), "
            "e.g. TEA2027. Used only when creating a new account; malformed codes are ignored."
        ),
    )
    app_version: str | None = Field(
        default=None, max_length=50,
        description="Optional app version such as 1.4.0, checked against a campaign's minimum app version.",
    )
    install_referral_code: str | None = Field(
        default=None, max_length=64,
        description=(
            "Optional referral code read from the Play install referrer. Used only when creating a "
            "new account and validated on the server; an invalid or ineligible code is ignored and "
            "never fails sign-in. Ignored when referral_code is also sent."
        ),
    )

    install_id: str | None = Field(
        default=None, min_length=8, max_length=128,
        description="Optional random id the app creates once per install; links sign-in to the install's first open.",
    )
    install_utm_source: str | None = Field(default=None, max_length=200, description="Optional utm_source from the Play install referrer.")
    install_utm_medium: str | None = Field(default=None, max_length=200, description="Optional utm_medium from the Play install referrer.")
    install_utm_content: str | None = Field(
        default=None, max_length=200,
        description="Optional utm_content from the Play install referrer; identifies a campaign's print batch.",
    )

    def install_utm(self) -> dict:
        return {
            "utm_source": self.install_utm_source, "utm_medium": self.install_utm_medium,
            "utm_campaign": self.campaign_code, "utm_content": self.install_utm_content,
        }

    @field_validator("referral_code")
    @classmethod
    def validate_referral_code(cls, value):
        return ReferralCodeRequest(referral_code=value).referral_code if value is not None else None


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
    "/me", response_model=AccountResponse,
    summary="Get Authenticated User Dashboard Profile",
    description=(
        "Returns the profile, optional wallet and optional host for the user identified "
        "by the Bearer access token. Host ratings are calculated from submitted ratings. "
        "No user ID is accepted; no authentication secrets are returned. "
        "Wallet is null when missing; existing wallets are active because wallets "
        "currently have no separate status field."
    ),
    responses={200: {"description": "User profile retrieved successfully."},
               401: {"description": "Missing, invalid, expired or non-access token, or unknown account."},
               403: {"description": "Account is inactive or temporarily suspended."}},
)
def get_my_profile(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    language: str = Depends(get_request_language),
):
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == current_user.id))
    host = db.scalar(select(Host).where(Host.user_id == current_user.id))
    return AccountResponse(
        message=translate("account.retrieved_success", language),
        data={
            "id": current_user.id,
            "google_id": current_user.google_id,
            "email": current_user.email,
            "name": current_user.name,
            "profile_picture": current_user.profile_picture,
            "is_active": current_user.is_active,
            "created_at": current_user.created_at,
            "preferred_language": current_user.preferred_language,
            "languages": list(current_user.languages or []),
            "wallet": {"id": wallet.id, "coin_balance": wallet.balance_coins,
                       "is_active": True} if wallet is not None else None,
            "host": AccountHost.model_validate(host) if host is not None else None,
        },
    )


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
        "A refresh token already exchanged in the last "
        "REFRESH_TOKEN_REUSE_GRACE_SECONDS (default 60) is accepted "
        "again while its replacement is still live, so a client "
        "that lost the reply is not signed out. "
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
                "or belongs to an inactive, suspended, pending-deletion or deleted account."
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

    try:
        # Serialize token rotation with account deletion and recovery.
        user = db.get(
            User, user_id, with_for_update=True, populate_existing=True
        )
        if getattr(user, "blocked_at", None) is not None:
            db.rollback()
            raise HTTPException(
                status_code=403,
                detail="This account is blocked.",
            )
        if user is None or not is_account_access_allowed(user):
            db.rollback()
            raise unauthorized

        revoked = revoke_refresh_token(
            db,
            UUID(token_id),
            request.refresh_token,
            rotation=True,
        )

        if not revoked:
            db.rollback()
            raise unauthorized

        new_refresh_token = register_refresh_token(
            db,
            user_id,
        )

        token_version = getattr(user, "token_version", 0) or 0
        new_access_token = (
            create_access_token(user_id)
            if token_version == 0
            else create_access_token(user_id, token_version=token_version)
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


def _registration_bonus(db: Session, user_id) -> dict | None:
    """Credit a new account's registration bonus; sign-in never fails because of it.

    A bonus that fails here stays pending and the offer worker retries it.
    """
    result = process_registration_bonus(db, user_id)
    if result is None:
        return None
    return {
        "grant_id": str(result.grant_id),
        "coins": result.coins,
        "expires_at": result.expires_at.isoformat(),
        "campaign_code": result.campaign_code,
        "description": result.description,
        "message": result.message,
        "wallet_transaction_id": str(result.wallet_transaction_id),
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
        "A new account may receive the first-registration bonus "
        "(global default, or the campaign named by campaign_code); "
        "registration_bonus describes it when this request credited it. "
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
                            "registration_bonus": {
                                "type": ["object", "null"],
                                "description": "Bonus credited by this request, otherwise null.",
                            },
                        },
                    },
                    "example": {
                        "success": True,
                        "message": "Login successful",
                        "is_new_user": False,
                        "registration_bonus": None,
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
                            "registration_bonus": {
                                "type": ["object", "null"],
                                "description": "Bonus credited by this request, otherwise null.",
                            },
                        },
                    },
                    "example": {
                        "success": True,
                        "message": "Registration successful",
                        "is_new_user": True,
                        "registration_bonus": {
                            "grant_id": "77777777-7777-4777-8777-777777777777",
                            "coins": 100,
                            "expires_at": "2027-01-20T10:00:00Z",
                            "campaign_code": "TEA2027",
                            "description": "Welcome to EmoTalker",
                            "message": "Welcome to EmoTalker! You've received 100 FREE coins for joining us.",
                            "wallet_transaction_id": "88888888-8888-4888-8888-888888888888",
                        },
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
        403: {
            "description": "The Emotalker account is inactive, suspended, pending deletion, "
            "past its recovery deadline or deleted."
        },
        409: {
            "description": "A conflicting account already uses the email."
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
    http_request: Request,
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

        if getattr(user, "deleted_at", None) is not None:
            raise HTTPException(status_code=403, detail="This account has been deleted.")
        if getattr(user, "blocked_at", None) is not None:
            raise HTTPException(status_code=403, detail="This account is blocked.")

        legacy_code = None
        if request.referral_code is not None:
            if not is_new_user:
                raise LocalizedHTTPException(
                    403,
                    "referral.claim_existing_account",
                )

            claim_referral(
                db,
                user.id,
                request.referral_code,
                source="signup",
                ip=client_ip(http_request, app_settings.account_deletion_trusted_proxies),
            )
        elif is_new_user and request.install_referral_code:
            # Lenient: a bad install referrer must never block registration.
            attribute_signup(
                db,
                user.id,
                request.install_referral_code,
                source="install_referrer",
                campaign=request.campaign_code,
                ip=client_ip(http_request, app_settings.account_deletion_trusted_proxies),
                utm=request.install_utm(),
                install_id=request.install_id,
            )
        elif is_new_user and (legacy_code := marketing_campaign_service.find_code(db, request.campaign_code)
                              or marketing_campaign_service.code_for_utm_campaign(db, request.campaign_code)):
            # Older posters carried the campaign only as utm_campaign (e.g. TEA2027),
            # and older app builds drop campaign codes that are not ten characters.
            attribute_signup(
                db,
                user.id,
                legacy_code.code,
                source="legacy_utm",
                campaign=request.campaign_code,
                ip=client_ip(http_request, app_settings.account_deletion_trusted_proxies),
                utm=request.install_utm(),
                install_id=request.install_id,
            )

        now = datetime.now(timezone.utc)
        if is_new_user:
            # A campaign code's own welcome bonus wins over the utm_campaign tag.
            bonus_code = marketing_campaign_service.bonus_code_for(
                db, request.referral_code or request.install_referral_code
                or (legacy_code.code if legacy_code else None),
            ) or request.campaign_code
            # Committed with the account; the bonus itself runs afterwards.
            record_signup_attribution(
                db,
                user,
                campaign_code=bonus_code,
                app_version=request.app_version,
                registered_at=now,
            )

        user.last_login_at = now
        token_version = getattr(user, "token_version", 0) or 0
        access_token = (
            create_access_token(user.id)
            if token_version == 0
            else create_access_token(user.id, token_version=token_version)
        )

        refresh_token = register_refresh_token(
            db,
            user.id,
        )

        db.commit()
        db.refresh(user)

    except HTTPException:
        db.rollback()
        raise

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

    except SuspendedUserError:
        db.rollback()

        raise HTTPException(
            status_code=403,
            detail=translate(
                "auth.account_suspended",
                language,
            ),
        )

    except PendingAccountDeletionError:
        db.rollback()
        raise LocalizedHTTPException(
            status_code=403, message_key="account_deletion.pending"
        )

    except AccountRecoveryPeriodExpiredError:
        db.rollback()
        raise LocalizedHTTPException(
            status_code=403, message_key="account_deletion.recovery_expired"
        )

    except DeletedUserError:
        db.rollback()
        raise LocalizedHTTPException(
            status_code=403, message_key="account_deletion.already_deleted"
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

    registration_bonus = _registration_bonus(db, user.id) if is_new_user else None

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
        "registration_bonus": registration_bonus,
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
