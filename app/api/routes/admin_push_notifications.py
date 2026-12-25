"""Admin push notifications: count an audience, send, and see what was sent."""
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Path, Query, Request
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.push_broadcast import (
    LINKS,
    PushAudience,
    PushAudienceResponse,
    PushBroadcastCreate,
    PushBroadcastListResponse,
    PushBroadcastResponse,
    PushLinksResponse,
)
from app.services.admin_audit_service import record_admin_write
from app.services import push_broadcast_service as service

router = APIRouter(prefix="/notifications", tags=["Admin"])


@router.get(
    "/links",
    response_model=PushLinksResponse,
    summary="App Screens a Notification Can Open",
    description="Lists the app screens an admin notification may open on tap, with a label for each. "
    "A host profile (/hosts/{host_id}) is also accepted. Requires notifications.read.",
    responses={403: {"description": "Missing notifications.read."}},
)
def list_links(_admin: AdminUser = Depends(require_permission("notifications.read"))):
    return {"success": True, "message": "Links retrieved",
            "data": [{"path": path, "label": label} for path, label in LINKS.items()]}


@router.post(
    "/audience",
    response_model=PushAudienceResponse,
    summary="Count a Notification Audience",
    description="Counts the users and phones a notification would reach (active, not blocked or deleted users "
    "with a registered phone), split by Android and iPhone. Sends nothing. Requires notifications.send.",
    responses={403: {"description": "Missing notifications.send."}},
)
def count_audience(
    body: PushAudience,
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("notifications.send")),
):
    return {"success": True, "message": "Audience counted", "data": service.count_audience(db, body)}


@router.post(
    "",
    status_code=201,
    response_model=PushBroadcastResponse,
    summary="Send a Push Notification",
    description="Saves the notification and starts sending it to every phone in the audience; the response "
    "returns at once with status sending, and the counts fill in as it goes. Only one broadcast to a group can "
    "send at a time. Audited. Requires notifications.send.",
    responses={
        403: {"description": "Missing notifications.send."},
        404: {"description": "The chosen user does not exist."},
        409: {"description": "Another group notification is still sending."},
        422: {"description": "Invalid fields, or nobody in the audience can get notifications."},
    },
)
def send_notification(
    body: PushBroadcastCreate,
    request: Request,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("notifications.send")),
):
    broadcast = service.create_broadcast(db, body, admin)
    record_admin_write(
        db, admin_id=admin.id, action="notifications.send", target_type="push_broadcast", target_id=broadcast.id,
        after={"title": body.title, "body": body.body, "link": body.link, "audience": body.audience,
               "platform": body.platform, "user_id": str(body.user_id) if body.user_id else None,
               "devices": broadcast.device_count},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    background.add_task(service.run_broadcast, broadcast.id)
    return {"success": True, "message": "Notification is being sent", "data": service.get_broadcast(db, broadcast.id)}


@router.get(
    "",
    response_model=PushBroadcastListResponse,
    summary="List Sent Push Notifications",
    description="Notifications sent from the admin panel, newest first, with who sent them and how many phones "
    "got them. Requires notifications.read.",
    responses={403: {"description": "Missing notifications.read."}},
)
def list_notifications(
    page: int = Query(1, ge=1, description="Page number, from 1."),
    limit: int = Query(20, ge=1, le=100, description="Notifications per page, up to 100."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("notifications.read")),
):
    return {"success": True, "message": "Notifications retrieved", "data": service.list_broadcasts(db, page, limit)}


@router.get(
    "/{notification_id}",
    response_model=PushBroadcastResponse,
    summary="Push Notification Details",
    description="One sent notification with its live counts; poll it while status is sending. "
    "Requires notifications.read.",
    responses={403: {"description": "Missing notifications.read."}, 404: {"description": "Not found."}},
)
def get_notification(
    notification_id: UUID = Path(description="UUID of the notification."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("notifications.read")),
):
    return {"success": True, "message": "Notification retrieved", "data": service.get_broadcast(db, notification_id)}
