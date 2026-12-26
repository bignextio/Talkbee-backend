"""Whether this app version should update; read by the app when it opens."""
from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.schemas.app_version import VERSION_PATTERN, AppPlatform, AppVersionStatusResponse
from app.services import app_version_service as service

router = APIRouter(prefix="/api/v1/app", tags=["App Updates"])


@router.get(
    "/version",
    response_model=AppVersionStatusResponse,
    summary="Check for an App Update",
    description="Compares the installed version and build with this platform's update policy, which is set "
    "separately for android and ios in the admin panel. update_type is none, optional (the user may skip it) "
    "or required (the app must update before it can be used; the API refuses other requests from it with 426). "
    "No sign-in needed, so it works on the splash screen.",
    responses={422: {"description": "Unknown platform, or a version or build that isn't a number."}},
)
def check_version(
    platform: AppPlatform = Query(description="This phone's platform: android or ios."),
    current_version: str = Query(
        max_length=20, pattern=VERSION_PATTERN.pattern, description="Installed version, e.g. 1.0.0."
    ),
    current_build_number: int = Query(ge=0, le=10_000_000, description="Installed build number, e.g. 97."),
    db: Session = Depends(get_db),
):
    policy = service.policy(db, platform)
    return {
        "success": True,
        "message": "Update status",
        "data": service.status(policy, current_version, current_build_number),
    }
