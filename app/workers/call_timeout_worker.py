"""Durably expire ringing calls; run with ``python -m app.workers.call_timeout_worker``."""
import asyncio
import logging
from datetime import datetime, timezone
from sqlalchemy import select
from app.core.config import settings
from app.core.database import SessionLocal
from app.core.redis import RedisConnectionManager
from app.models.call import Call
from app.models.host import Host
from app.models.outbox_event import OutboxEvent
from app.models.user import User
from app.services.presence_service import PresenceService

log = logging.getLogger(__name__)

def _expire_batch():
    with SessionLocal() as db:
        calls = db.scalars(select(Call).where(Call.status == "ringing", Call.expires_at <= datetime.now(timezone.utc)).with_for_update(skip_locked=True).limit(50)).all()
        notifications = []
        for call in calls:
            call.status = "failed"
            call.failure_reason = "no_answer"
            host = db.get(Host, call.host_id)
            caller = db.get(User, call.caller_id)
            for target, kind in ((str(call.host_id), "host"), (str(call.caller_id), "caller")):
                db.add(OutboxEvent(event_type="call_timeout", aggregate_id=call.id, payload={"target_id": target, "target_type": kind, "host_id": str(call.host_id), "call_id": str(call.id), "status": "failed", "reason": "no_answer"}))
            notifications.append((call.host_id, call.id))
        db.commit()
        return notifications

async def run() -> None:
    manager = RedisConnectionManager()
    redis = await manager.connect()
    presence = PresenceService(redis)
    try:
        while True:
            notifications = await asyncio.to_thread(_expire_batch)
            for host_id, call_id in notifications:
                try:
                    # The call is already failed in PostgreSQL; safe release only
                    # clears the reservation when it still references this call.
                    with SessionLocal() as db:
                        await presence.release_host_reservation(db, host_id, call_id)
                except Exception:
                    log.exception("Could not release expired call reservation %s", call_id)
            await asyncio.sleep(2)
    finally:
        await manager.close()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(run())
