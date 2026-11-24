"""Call initiation and host incoming-call actions."""
from uuid import UUID
from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_livekit_service, get_presence_service
from app.models.user import User
from app.schemas.call import CallTokenResponse, RejectCallRequest, StartCallRequest
from app.services import call_service
from app.services.presence_service import PresenceService
from app.services.livekit_service import LiveKitService

router = APIRouter(prefix="/api/v1/calls", tags=["Calls"])

@router.post("/start", status_code=status.HTTP_201_CREATED, responses={401:{"description":"Authentication required"},409:{"description":"Caller or host is busy"},422:{"description":"Invalid request"}}, description="Start an audio or video call with an available host. Requires a bearer JWT.")
async def start_call(payload: StartCallRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.start_call(db, current_user, payload, presence)

@router.post("/{call_id}/accept")
async def accept_call(call_id: UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.accept_call(db, current_user, call_id, presence)

@router.post("/{call_id}/reject")
async def reject_call(call_id: UUID, payload: RejectCallRequest = RejectCallRequest(), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.reject_call(db, current_user, call_id, payload.reason if payload else "host_rejected", presence)

@router.post("/{call_id}/cancel")
async def cancel_call(call_id: UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.cancel_call(db, current_user, call_id, presence)

@router.post(
    "/{call_id}/token",
    response_model=CallTokenResponse,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "User is not a call participant"},
        404: {"description": "Call not found"},
        409: {"description": "Call is not accepted"},
        503: {"description": "LiveKit token service is unavailable"},
    },
    description="Generate a short-lived, room-scoped LiveKit token for the authenticated caller or assigned host of an accepted call.",
)
async def generate_call_token(
    call_id: UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    livekit: LiveKitService = Depends(get_livekit_service),
):
    return await call_service.generate_participant_token(db, call_id, current_user, livekit)
