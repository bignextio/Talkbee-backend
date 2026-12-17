from sqlalchemy.orm import Session

from app.models.admin_audit_log import AdminAuditLog

_SECRET_KEYS = {
    "password",
    "hashed_password",
    "password_hash",
    "token",
    "access_token",
    "refresh_token",
    "token_hash",
    "secret",
    "api_key",
    "authorization",
    "credential",
}


def _safe_snapshot(value):
    if value is None:
        return None
    if isinstance(value, dict):
        return {key: _safe_snapshot(val) for key, val in value.items() if key.casefold() not in _SECRET_KEYS}
    if isinstance(value, (list, tuple)):
        return [_safe_snapshot(item) for item in value]
    return value


def record_admin_write(db: Session, *, admin_id, action: str, target_type: str, target_id=None, before=None, after=None, ip_address=None):
    """Add a secret-free admin action record to the current transaction."""
    entry = AdminAuditLog(admin_id=admin_id, action=action, target_type=target_type,
        target_id=str(target_id) if target_id is not None else None,
        before_json=_safe_snapshot(before), after_json=_safe_snapshot(after), ip_address=ip_address)
    db.add(entry)
    return entry
