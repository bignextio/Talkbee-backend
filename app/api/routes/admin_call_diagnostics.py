"""Admin review of the diagnostic logs both phones uploaded for a call."""
from uuid import UUID

from fastapi import APIRouter, Depends, Path
from sqlalchemy.orm import Session

from app.core.admin_Permissions import require_permission
from app.core.database import get_db
from app.models.admin_user import AdminUser
from app.schemas.call_diagnostic_log import AdminCallDiagnosticsResponse
from app.services.call_diagnostic_service import admin_call_diagnostics

router = APIRouter(prefix="/calls", tags=["Admin"])


@router.get(
    "/{call_id}/diagnostics",
    response_model=AdminCallDiagnosticsResponse,
    summary="Call Diagnostic Logs (Both Phones)",
    description=(
        "Returns every diagnostic line the caller's and the host's apps uploaded for this call, in "
        "time order, with one session per phone (platform, OS, app version, device, line and error "
        "counts). Times come from each phone's clock. Requires call_logs.read."
    ),
    responses={403: {"description": "Missing call_logs.read."}, 404: {"description": "Call not found."}},
)
def get_call_diagnostics(
    call_id: UUID = Path(description="UUID of the call."),
    db: Session = Depends(get_db),
    _admin: AdminUser = Depends(require_permission("call_logs.read")),
):
    return {
        "success": True,
        "message": "Call diagnostics retrieved successfully",
        "data": admin_call_diagnostics(db, call_id),
    }
