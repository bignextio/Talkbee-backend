"""Diagnostic log upload from the call screen of each participant's app."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.schemas.call_diagnostic_log import DiagnosticUploadRequest, DiagnosticUploadResponse
from app.services import call_diagnostic_service

router = APIRouter(prefix="/api/v1/calls", tags=["Calls"])


@router.post(
    "/{call_id}/diagnostics",
    response_model=DiagnosticUploadResponse,
    summary="Upload Call Diagnostic Logs",
    description=(
        "Stores diagnostic log lines recorded by the authenticated participant's app for this call: "
        "permission results, connection steps, media errors and app lifecycle. Only the caller or the "
        "host of the call may upload, within the upload window after the call started. Lines are "
        "deduplicated by session_id and seq, so a retried upload is safe. Messages are redacted again "
        "on the server. Requires a Bearer access token."
    ),
    responses={
        401: {"description": "Authentication required."},
        403: {"description": "The user is not a participant of this call."},
        404: {"description": "Call not found."},
        409: {"description": "The call is too old to accept logs."},
        422: {"description": "Invalid body."},
        503: {"description": "Log storage unavailable."},
    },
)
def upload_call_diagnostics(
    payload: DiagnosticUploadRequest,
    call_id: UUID = Path(description="UUID of the call the lines belong to."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        data = call_diagnostic_service.store_upload(db, current_user, call_id, payload)
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        raise HTTPException(503, "Could not store call logs.") from exc
    return {"success": True, "data": data}
