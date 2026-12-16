"""Account status checks for moderation and account deletion."""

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


def is_account_pending_deletion(user: User) -> bool:
    """Return True when an account is pending deletion."""

    return (
        user.is_deletion_requested
        and user.deleted_at is None
    )


def is_account_deleted(user: User) -> bool:
    """Return True when an account has been deleted."""

    return user.deleted_at is not None


def is_account_recovery_expired(
    user: User,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when the account recovery deadline has passed."""

    if not is_account_pending_deletion(user):
        return False

    if user.scheduled_deletion_at is None:
        return True

    current_time = (
        now if now is not None
        else datetime.now(timezone.utc)
    )

    return user.scheduled_deletion_at <= current_time


def is_account_access_allowed(
    user: User,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True when an account can access normal application APIs."""

    return (
        user.is_active
        and not is_account_suspended(user, now=now)
        and not is_account_pending_deletion(user)
        and not is_account_deleted(user)
    )
