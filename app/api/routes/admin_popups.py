"""Admin app popups: offers and alerts shown when the app opens."""
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.app_popup import (
    AppPopupDeleteResponse,
    AppPopupListResponse,
    AppPopupResponse,
    AppPopupWrite,
)
from app.services import app_popup_service as service
from app.services.admin_audit_service import record_admin_write

router = APIRouter(prefix="/popups", tags=["Admin"])

_WRITE_ERRORS = {
    403: {"description": "Missing popups.write."},
    404: {"description": "The popup or the chosen user does not exist."},
    422: {"description": "Invalid fields, for example a link that is not an app screen."},
}


def _audit(db: Session, request: Request, admin: AdminUser, action: str, popup_id: UUID, body=None) -> None:
    record_admin_write(
        db, admin_id=admin.id, action=action, target_type="app_popup", target_id=popup_id,
        after=body.model_dump(mode="json") if body is not None else None,
        ip_address=request.client.host if request.client else None,
    )
    db.commit()


@router.get(
    "",
    response_model=AppPopupListResponse,
    summary="List App Popups",
    description="Popups shown when the app opens, newest first, with their status (live, scheduled, ended or "
    "off) and how many users saw and tapped each. Requires popups.read.",
    responses={403: {"description": "Missing popups.read."}},
)
def list_popups(
    page: int = Query(1, ge=1, description="Page number, from 1."),
    limit: int = Query(20, ge=1, le=100, description="Popups per page, up to 100."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("popups.read")),
):
    return {"success": True, "message": "Popups retrieved", "data": service.list_page(db, page, limit)}


@router.post(
    "",
    status_code=201,
    response_model=AppPopupResponse,
    summary="Create an App Popup",
    description="Creates a popup. It shows to its audience from starts_at (or now) until ends_at, at the chosen "
    "frequency, and its button opens the chosen app screen. Audited. Requires popups.write.",
    responses=_WRITE_ERRORS,
)
def create_popup(
    body: AppPopupWrite,
    request: Request,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("popups.write")),
):
    popup = service.create(db, body, admin)
    _audit(db, request, admin, "popups.create", popup.id, body)
    return {"success": True, "message": "Popup saved", "data": service.item(db, popup.id)}


@router.get(
    "/{popup_id}",
    response_model=AppPopupResponse,
    summary="App Popup Details",
    description="One popup with its status and counts. Requires popups.read.",
    responses={403: {"description": "Missing popups.read."}, 404: {"description": "Not found."}},
)
def get_popup(
    popup_id: UUID = Path(description="UUID of the popup."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("popups.read")),
):
    return {"success": True, "message": "Popup retrieved", "data": service.item(db, popup_id)}


@router.put(
    "/{popup_id}",
    response_model=AppPopupResponse,
    summary="Update an App Popup",
    description="Replaces every field of a popup; send is_active false to turn it off. Users who already saw it "
    "keep their views, so a once popup does not show to them again. Audited. Requires popups.write.",
    responses=_WRITE_ERRORS,
)
def update_popup(
    body: AppPopupWrite,
    request: Request,
    popup_id: UUID = Path(description="UUID of the popup."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("popups.write")),
):
    service.replace(db, popup_id, body)
    _audit(db, request, admin, "popups.update", popup_id, body)
    return {"success": True, "message": "Popup saved", "data": service.item(db, popup_id)}


@router.delete(
    "/{popup_id}",
    response_model=AppPopupDeleteResponse,
    summary="Delete an App Popup",
    description="Deletes a popup and its view counts. Audited. Requires popups.write.",
    responses={403: {"description": "Missing popups.write."}, 404: {"description": "Not found."}},
)
def delete_popup(
    request: Request,
    popup_id: UUID = Path(description="UUID of the popup."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("popups.write")),
):
    service.delete(db, popup_id)
    _audit(db, request, admin, "popups.delete", popup_id)
    return {"success": True, "message": "Popup deleted"}
