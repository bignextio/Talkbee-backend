"""Call initiation and host incoming-call actions."""
from uuid import UUID
from fastapi import APIRouter, Depends, Path, status
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.dependencies import get_current_user, get_livekit_service, get_presence_service
from app.models.user import User
from app.schemas.call import (CallAcceptedResponse, CallStateResponse, CallTokenResponse, EndCallRequest, EndCallResponse, RejectCallRequest, StartCallRequest, StartCallResponse)
from app.services import call_service
from app.services.presence_service import PresenceService
from app.services.livekit_service import LiveKitService

router = APIRouter(prefix="/api/v1/calls", tags=["Calls"])

@router.post("/start", response_model=StartCallResponse, status_code=status.HTTP_201_CREATED, summary="Start Audio or Video Call", responses={400:{"description":"Caller or host is ineligible, media/rate is not configured, or balance is insufficient."},401:{"description":"Authentication required."},404:{"description":"Host profile not found."},409:{"description":"Host is unavailable or caller/host already has an active call."},422:{"description":"Invalid request body."},503:{"description":"Host presence service is unavailable."}}, description="Starts a call for the authenticated caller using the requested host profile and media type. The backend checks account state, Redis host availability, media support, configured per-minute rate, wallet eligibility, and active-call conflicts. It reserves the host and commits the call with a durable incoming-call event. No coins are deducted and no LiveKit token is issued; after the host accepts, each participant requests a token from the token endpoint.")
async def start_call(payload: StartCallRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.start_call(db, current_user, payload, presence)

@router.post("/{call_id}/accept", response_model=CallAcceptedResponse, summary="Accept Incoming Call", description="Allows the active host account assigned to a ringing call to accept it. The call row is locked and must still be within its ringing deadline. After success, the host reservation is promoted to busy; request a LiveKit token separately to join the stored room.", responses={200:{"description":"Call accepted."},401:{"description":"Authentication required."},403:{"description":"The authenticated host does not own this call."},404:{"description":"Call or host profile not found."},409:{"description":"Call is not ringing or its deadline has passed."}})
async def accept_call(call_id: UUID = Path(description="UUID of the ringing call to accept."), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.accept_call(db, current_user, call_id, presence)

@router.post("/{call_id}/reject", response_model=CallStateResponse, summary="Reject Incoming Call", description="Allows the assigned active host to reject a ringing call before its deadline. The rejection reason is recorded, the host reservation is released if it still belongs to this call, and no wallet or earnings entries are created.", responses={200:{"description":"Call rejected."},401:{"description":"Authentication required."},403:{"description":"The authenticated host does not own this call."},404:{"description":"Call or host profile not found."},409:{"description":"Call is no longer ringing or has expired."},422:{"description":"Invalid rejection request."}})
async def reject_call(call_id: UUID = Path(description="UUID of the ringing call to reject."), payload: RejectCallRequest = RejectCallRequest(), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.reject_call(db, current_user, call_id, payload.reason if payload else "host_rejected", presence)

@router.post("/{call_id}/cancel", response_model=CallStateResponse, summary="Cancel Outgoing Call", description="Allows the caller who created a ringing call to cancel it. The backend verifies caller ownership, transitions the call to cancelled, and releases only that call's matching host reservation.", responses={200:{"description":"Call cancelled."},401:{"description":"Authentication required."},403:{"description":"The authenticated user did not create this call."},404:{"description":"Call not found."},409:{"description":"Call is no longer ringing."}})
async def cancel_call(call_id: UUID = Path(description="UUID of the outgoing call to cancel."), current_user: User = Depends(get_current_user), db: Session = Depends(get_db), presence: PresenceService = Depends(get_presence_service)):
    return await call_service.cancel_call(db, current_user, call_id, presence)

@router.post(
    "/{call_id}/end",
    response_model=EndCallResponse,
    summary="End an Accepted Call",
    description="Ends an accepted call for its authenticated caller or assigned host. Duration is calculated from the trusted connected_at timestamp; an accepted call that never connected ends with zero duration. Callers and hosts may use only user_ended. Ringing calls must use the caller cancel or host reject endpoint. Cleanup and call_ended notifications are persisted before external operations and retried by the background workers.",
    responses={200:{"description":"Call ended, or the existing end result returned idempotently."},401:{"description":"Authentication required."},403:{"description":"Authenticated user is not a participant or requested a system-only reason."},404:{"description":"Call not found."},409:{"description":"Call is ringing, initiated, rejected, cancelled, failed, or otherwise not accepted."},422:{"description":"Invalid request body or reason."}},
)
async def end_call(
    call_id: str = Path(description="UUID of the accepted call to end.", json_schema_extra={"format": "uuid"}),
    payload: EndCallRequest = EndCallRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return await call_service.end_call(db, call_id, current_user, payload.reason)

@router.post(
    "/{call_id}/token",
    tags=["LiveKit"],
    summary="Generate LiveKit Participant Token",
    response_model=CallTokenResponse,
    responses={
        401: {"description": "Authentication required"},
        403: {"description": "User is not a call participant"},
        404: {"description": "Call not found"},
        409: {"description": "Call is not accepted"},
        503: {"description": "LiveKit token service is unavailable"},
    },
    description="Generates a short-lived, room-scoped LiveKit token for the caller or host assigned to an accepted call. Participant identity, role, room, media type, and publish sources come from the authenticated account and stored call; clients cannot supply them. Audio permits microphone publishing; video permits microphone and camera. Tokens expire after the configured lifetime. This endpoint does not alter call, wallet, billing, or presence state. Call it again to refresh, which repeats authorization and accepted-status checks.",
)
async def generate_call_token(
    call_id: UUID = Path(description="UUID of an accepted call for which the authenticated participant needs a token."),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    livekit: LiveKitService = Depends(get_livekit_service),
):
    return await call_service.generate_participant_token(db, call_id, current_user, livekit)
