"""Popups the app shows when it opens: offers and alerts from the admin panel."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.schemas.app_popup import DuePopupsResponse, PopupEventResponse
from app.services import app_popup_service as service

router = APIRouter(prefix="/api/v1/popups", tags=["Popups"])


@router.get(
    "/due",
    response_model=DuePopupsResponse,
    summary="Popups to Show Now",
    description="Popups due for the authenticated user (Bearer access token) on this platform right now, the one "
    "to show first at the top. A popup is due while it is live, the user is in its audience, and its frequency "
    "allows it (once: never seen; daily: not seen in 24 hours; every_open: always). Call seen when one is shown.",
    responses={401: {"description": "Missing or invalid access token."}},
)
def due(
    platform: Literal["android", "ios"] = Query(description="This phone's platform: android or ios."),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    return {"success": True, "message": "Popups retrieved", "data": service.due_popups(db, user, platform)}


@router.post(
    "/{popup_id}/seen",
    response_model=PopupEventResponse,
    summary="Mark a Popup Seen",
    description="Records that the authenticated user (Bearer access token) saw the popup; a once popup then stops "
    "showing to them and a daily one waits 24 hours.",
    responses={401: {"description": "Missing or invalid access token."}, 404: {"description": "Popup not found."}},
)
def seen(
    popup_id: UUID = Path(description="UUID of the popup."),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    service.record(db, user, popup_id, tapped=False)
    return {"success": True, "message": "Recorded"}


@router.post(
    "/{popup_id}/tap",
    response_model=PopupEventResponse,
    summary="Mark a Popup Tapped",
    description="Records that the authenticated user (Bearer access token) tapped the popup's button.",
    responses={401: {"description": "Missing or invalid access token."}, 404: {"description": "Popup not found."}},
)
def tap(
    popup_id: UUID = Path(description="UUID of the popup."),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    service.record(db, user, popup_id, tapped=True)
    return {"success": True, "message": "Recorded"}
