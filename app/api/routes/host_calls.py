"""Host call recovery endpoint."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.models.user import User
from app.services.call_service import get_incoming_calls

router = APIRouter(prefix="/api/v1/hosts/me/calls", tags=["Host Calls"])

@router.get("/incoming")
async def incoming_calls(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return await get_incoming_calls(db, current_user)
