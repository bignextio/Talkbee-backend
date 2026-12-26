"""Admin app update policies: latest and minimum supported version per platform."""
from fastapi import APIRouter, Depends, Path, Request
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.app_version import (
    AppPlatform,
    AppVersionPolicyListResponse,
    AppVersionPolicyResponse,
    AppVersionPolicyWrite,
)
from app.services import app_version_service as service
from app.services.admin_audit_service import record_admin_write

router = APIRouter(prefix="/app-versions", tags=["Admin"])


@router.get(
    "",
    response_model=AppVersionPolicyListResponse,
    summary="List App Update Policies",
    description="The update policy of each platform (android, then ios): latest and minimum supported version "
    "and build, force update, whether updates are on, the store link and release notes. Requires "
    "app_updates.read.",
    responses={403: {"description": "Missing app_updates.read."}},
)
def list_policies(
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("app_updates.read")),
):
    items = service.list_items(db)
    db.commit()
    return {"success": True, "message": "Update policies retrieved", "data": items}


@router.put(
    "/{platform}",
    response_model=AppVersionPolicyResponse,
    summary="Save an App Update Policy",
    description="Replaces one platform's update policy. Apps on that platform below the minimum supported "
    "version (or below the latest, with force update) must update; the API refuses their requests with 426 "
    "within 30 seconds. The store link must be the platform's store and is required while updates are on. "
    "Audited. Requires app_updates.write.",
    responses={
        403: {"description": "Missing app_updates.write."},
        422: {"description": "Invalid fields, e.g. a minimum newer than the latest or a wrong store link."},
    },
)
def save_policy(
    body: AppVersionPolicyWrite,
    request: Request,
    platform: AppPlatform = Path(description="android or ios."),
    db: Session = Depends(get_db),
    admin: AdminUser = Depends(require_permission("app_updates.write")),
):
    item = service.save(db, platform, body, admin)
    record_admin_write(
        db, admin_id=admin.id, action="app_updates.update", target_type="app_version_policy", target_id=platform,
        after={"platform": platform, **body.model_dump(mode="json")},
        ip_address=request.client.host if request.client else None,
    )
    db.commit()
    # Enforced at once by this worker; the others reread within 30 seconds.
    service.remember(service.policy(db, platform))
    return {"success": True, "message": "Update policy saved", "data": item}
