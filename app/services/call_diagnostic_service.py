"""Store and read the diagnostic logs each phone uploads for a call.

Each participant's app uploads its own lines (permissions, connection steps,
media errors, lifecycle). Admins read both sides of one call together, so a
call that failed on the other phone can be diagnosed without that phone.
"""
import json
import re
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import String, case, cast, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.call import Call
from app.models.call_diagnostic_log import CallDiagnosticLog
from app.models.host import Host
from app.models.user import User
from app.schemas.call_diagnostic_log import DiagnosticUploadRequest

MAX_DETAILS_CHARS = 4000
ADMIN_MAX_LINES = 6000
_PURGE_INTERVAL_SECONDS = 3600
_last_purge = 0.0

_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")
_BEARER = re.compile(r"Bearer\s+[^\s,;]+", re.IGNORECASE)
_SECRET_FIELD = re.compile(
    r"(token|authorization|password|secret|api[_-]?key|credential)([\"']?\s*[=:]\s*[\"']?)[^\s,;&\"'}]+",
    re.IGNORECASE,
)


def redact(value: str) -> str:
    """Remove anything that looks like a credential, as a second line of defence."""
    value = _JWT.sub("<redacted-jwt>", value)
    value = _BEARER.sub("Bearer <redacted>", value)
    return _SECRET_FIELD.sub(lambda m: f"{m.group(1)}=<redacted>", value)


def _clean_details(details: dict | None) -> dict | None:
    if not details:
        return None

    def clean(item):
        if isinstance(item, str):
            return redact(item)[:1000]
        if isinstance(item, dict):
            return {
                str(key)[:64]: ("<redacted>" if _SECRET_FIELD.match(f"{key}=x") else clean(val))
                for key, val in list(item.items())[:50]
            }
        if isinstance(item, list):
            return [clean(val) for val in item[:50]]
        return item

    cleaned = clean(details)
    if len(json.dumps(cleaned, default=str)) > MAX_DETAILS_CHARS:
        return {"note": "details too large; dropped"}
    return cleaned


def participant_role(db: Session, call: Call, user_id: UUID) -> str | None:
    if call.caller_id == user_id:
        return "caller"
    host_user_id = db.scalar(select(Host.user_id).where(Host.id == call.host_id))
    return "host" if host_user_id == user_id else None


def _purge_expired(db: Session, now: datetime) -> None:
    """Delete lines past retention, at most once an hour per worker process."""
    global _last_purge
    if time.monotonic() - _last_purge < _PURGE_INTERVAL_SECONDS:
        return
    _last_purge = time.monotonic()
    cutoff = now - timedelta(days=settings.CALL_DIAGNOSTIC_RETENTION_DAYS)
    db.execute(delete(CallDiagnosticLog).where(CallDiagnosticLog.created_at < cutoff))


def store_upload(
    db: Session, user: User, call_id: UUID, payload: DiagnosticUploadRequest,
    *, now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    call = db.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "Call not found.")
    role = participant_role(db, call, user.id)
    if role is None:
        raise HTTPException(403, "Only the caller or host of this call can upload its logs.")
    created = call.created_at if call.created_at.tzinfo else call.created_at.replace(tzinfo=timezone.utc)
    if now - created > timedelta(hours=settings.CALL_DIAGNOSTIC_UPLOAD_WINDOW_HOURS):
        raise HTTPException(409, "This call is too old to accept logs.")

    stored = db.scalar(
        select(func.count()).select_from(CallDiagnosticLog).where(
            CallDiagnosticLog.call_id == call_id, CallDiagnosticLog.user_id == user.id,
        )
    ) or 0
    room = max(0, settings.CALL_DIAGNOSTIC_MAX_LINES_PER_CALL_USER - stored)
    lines = sorted(payload.lines, key=lambda line: line.seq)
    kept, dropped = lines[:room], max(0, len(lines) - room)

    accepted = 0
    if kept:
        rows = [{
            "call_id": call_id,
            "user_id": user.id,
            "role": role,
            "session_id": payload.session_id,
            "seq": line.seq,
            "level": line.level,
            "category": line.category,
            "message": redact(line.message),
            "details": _clean_details(line.details),
            "logged_at": line.logged_at,
            "platform": payload.platform,
            "os_version": payload.os_version,
            "app_version": payload.app_version,
            "device_model": payload.device_model,
        } for line in kept]
        result = db.execute(
            insert(CallDiagnosticLog).values(rows)
            .on_conflict_do_nothing(constraint="uq_call_diagnostic_logs_session_seq")
            .returning(CallDiagnosticLog.id)
        )
        accepted = len(result.fetchall())
    _purge_expired(db, now)
    return {"accepted": accepted, "duplicates": len(kept) - accepted, "dropped": dropped}


def diagnostic_counts(db: Session, call_ids: list[UUID]) -> dict[UUID, tuple[int, int]]:
    """Lines and errors per call, both sides together."""
    if not call_ids:
        return {}
    rows = db.execute(
        select(
            CallDiagnosticLog.call_id,
            func.count(),
            func.count(case((CallDiagnosticLog.level == "error", 1))),
        ).where(CallDiagnosticLog.call_id.in_(call_ids)).group_by(CallDiagnosticLog.call_id)
    ).all()
    return {call_id: (int(total), int(errors)) for call_id, total, errors in rows}


def _party(user: User | None) -> dict:
    return {
        "user_id": user.id if user else None,
        "name": user.name if user else None,
        "email": user.email if user else None,
    }


def admin_call_diagnostics(db: Session, call_id: UUID) -> dict:
    call = db.get(Call, call_id)
    if call is None:
        raise HTTPException(404, "Call not found.")
    caller = db.get(User, call.caller_id)
    host = db.get(Host, call.host_id)
    host_user = db.get(User, host.user_id) if host else None

    sessions = db.execute(
        select(
            CallDiagnosticLog.session_id,
            func.min(CallDiagnosticLog.role),
            func.min(cast(CallDiagnosticLog.user_id, String)),
            func.min(CallDiagnosticLog.platform),
            func.max(CallDiagnosticLog.os_version),
            func.max(CallDiagnosticLog.app_version),
            func.max(CallDiagnosticLog.device_model),
            func.min(CallDiagnosticLog.logged_at),
            func.max(CallDiagnosticLog.logged_at),
            func.count(),
            func.count(case((CallDiagnosticLog.level == "error", 1))),
            func.count(case((CallDiagnosticLog.level == "warning", 1))),
        ).where(CallDiagnosticLog.call_id == call_id)
        .group_by(CallDiagnosticLog.session_id)
        .order_by(func.min(CallDiagnosticLog.logged_at))
    ).all()
    lines = db.scalars(
        select(CallDiagnosticLog).where(CallDiagnosticLog.call_id == call_id)
        .order_by(CallDiagnosticLog.logged_at, CallDiagnosticLog.session_id, CallDiagnosticLog.seq)
        .limit(ADMIN_MAX_LINES + 1)
    ).all()
    return {
        "call_id": call.id,
        "call_type": call.call_type,
        "status": call.status,
        "end_reason": call.termination_reason or call.failure_reason,
        "created_at": call.created_at,
        "connected_at": call.connected_at,
        "ended_at": call.ended_at,
        "caller": _party(caller),
        "host": _party(host_user),
        "sessions": [{
            "session_id": row[0], "role": row[1], "user_id": UUID(row[2]), "platform": row[3],
            "os_version": row[4], "app_version": row[5], "device_model": row[6],
            "first_logged_at": row[7], "last_logged_at": row[8], "line_count": row[9],
            "error_count": row[10], "warning_count": row[11],
        } for row in sessions],
        "lines": [{
            "id": line.id, "session_id": line.session_id, "role": line.role, "seq": line.seq,
            "level": line.level, "category": line.category, "message": line.message,
            "details": line.details, "logged_at": line.logged_at, "received_at": line.created_at,
        } for line in lines[:ADMIN_MAX_LINES]],
        "truncated": len(lines) > ADMIN_MAX_LINES,
    }
