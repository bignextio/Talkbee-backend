"""Push tokens of signed-in phones: /api/v1/devices.

A host's phone needs a token to ring for calls while the app is closed.
The app registers it at every start and removes it before signing out.
"""

import logging

from fastapi import APIRouter, Depends
from sqlalchemy import delete, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.core.database import get_db
from app.core.dependencies import get_current_user, get_presence_service
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import get_request_language
from app.models.device_push_token import DevicePushToken
from app.models.user import User
from app.schemas.device_push import PushTokenDeleteRequest, PushTokenRequest, PushTokenResponse
from app.services import host_background_service as host_background
from app.services import push_service
from app.services.presence_service import PresenceService

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/devices", tags=["Devices"])

_RESPONSES = {
    401: {"description": "Authentication required."},
    422: {"description": "Invalid token or platform."},
    503: {"description": "Storage is temporarily unavailable."},
}


def _save(db: Session, user_id, body: PushTokenRequest) -> bool:
    row = db.scalar(
        select(DevicePushToken).where(DevicePushToken.kind == body.kind, DevicePushToken.token == body.token)
    )
    if row is None:
        row = DevicePushToken(kind=body.kind, token=body.token)
        db.add(row)
    # A phone that signs in to another account now rings for that account.
    row.user_id = user_id
    row.platform = body.platform
    row.app_version = body.app_version
    row.failure_count = 0
    db.commit()
    return push_service.can_ring(push_service.targets_for_user(db, user_id))


def _remove(db: Session, user_id, body: PushTokenDeleteRequest) -> bool:
    db.execute(
        delete(DevicePushToken).where(
            DevicePushToken.user_id == user_id,
            DevicePushToken.kind == body.kind,
            DevicePushToken.token == body.token,
        )
    )
    db.commit()
    return push_service.can_ring(push_service.targets_for_user(db, user_id))


async def _refresh_presence(db: Session, presence: PresenceService, user: User) -> None:
    try:
        await host_background.refresh_after_token_change(db, presence, user.id)
    except Exception:
        # The token is saved; presence catches up on the next availability change.
        logger.exception("Background availability refresh failed")


@router.put(
    "/push-token",
    response_model=PushTokenResponse,
    summary="Register Push Token",
    description=(
        "Save this phone's push token for the authenticated user (Bearer access token). "
        "Request body: platform, kind, token and optional app_version. Call it at every app "
        "start and whenever the token changes. For a host who is accepting calls, this keeps "
        "them available with the app closed: calls then ring the phone through the push."
    ),
    responses=_RESPONSES,
)
async def register_push_token(
    body: PushTokenRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
    _language: str = Depends(get_request_language),
):
    try:
        can_ring = await run_in_threadpool(_save, db, current_user.id, body)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Saving the push token failed")
        raise LocalizedHTTPException(status_code=503, message_key="common.internal_error") from None
    await _refresh_presence(db, presence, current_user)
    return {"success": True, "message": "Push token saved", "data": {"can_ring": can_ring}}


@router.delete(
    "/push-token",
    response_model=PushTokenResponse,
    summary="Remove Push Token",
    description=(
        "Remove this phone's push token from the authenticated user (Bearer access token), "
        "for example before signing out. Request body: kind and token. A host with no phone "
        "left to ring stops being available once the app closes."
    ),
    responses=_RESPONSES,
)
async def remove_push_token(
    body: PushTokenDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    presence: PresenceService = Depends(get_presence_service),
    _language: str = Depends(get_request_language),
):
    try:
        can_ring = await run_in_threadpool(_remove, db, current_user.id, body)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Removing the push token failed")
        raise LocalizedHTTPException(status_code=503, message_key="common.internal_error") from None
    await _refresh_presence(db, presence, current_user)
    return {"success": True, "message": "Push token removed", "data": {"can_ring": can_ring}}
