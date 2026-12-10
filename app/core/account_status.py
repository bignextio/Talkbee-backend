"""Account status checks for BIGNEXT-35 moderation."""

from datetime import datetime, timezone

from app.models.user import User


def is_account_suspended(
    user: User,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when an account has an active suspension."""

    if user.suspended_until is None:
        return False

    current_time = now if now is not None else datetime.now(timezone.utc)

    return user.suspended_until > current_time


def is_account_access_allowed(
    user: User,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when an account is active and not suspended."""

    return user.is_active and not is_account_suspended(
        user,
        now=now,
    )