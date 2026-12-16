
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.account_status import (
    is_account_suspended,
    is_account_pending_deletion,
    is_account_deleted,
    is_account_recovery_expired,
)

from app.core.config import settings
from app.models.user import User
from app.services.wallet_service import get_or_create_wallet


class GoogleAccountConflictError(Exception):
    """A Google account conflicts with an existing account."""


class InactiveUserError(Exception):
    """The user account has been deactivated."""


class SuspendedUserError(Exception):
    """The user account is temporarily suspended."""


class PendingAccountDeletionError(Exception):
    """The user account is pending deletion."""


class AccountRecoveryPeriodExpiredError(Exception):
    """The account recovery period has expired."""


class DeletedUserError(Exception):
    """The user account has been permanently deleted."""


def _validate_google_user(user: User) -> None:
    """Validate account eligibility before normal login."""

    if is_account_deleted(user):
        raise DeletedUserError()

    if is_account_pending_deletion(user):

        if is_account_recovery_expired(user):
            raise AccountRecoveryPeriodExpiredError()

        raise PendingAccountDeletionError()

    if not user.is_active:
        raise InactiveUserError()

    # BIGNEXT-35: Temporary suspension enforcement.
    if is_account_suspended(user):
        raise SuspendedUserError()


def _get_google_user(
    db: Session,
    google_id: str,
) -> User | None:
    """Retrieve and lock an existing Google user."""

    statement = (
        select(User)
        .where(User.google_id == google_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    return db.scalar(statement)


def get_or_create_google_user(
    db: Session,
    google_user: dict,
) -> tuple[User, bool]:
    """Find or create a TalkBee user from verified Google claims.

    Returns:
        (user, is_new_user)
    """

    google_id = google_user["google_id"]
    email = google_user["email"].strip().casefold()

    # Step 1: Look for an existing Google account.
    user = _get_google_user(
        db,
        google_id,
    )

    if user is not None:

        _validate_google_user(user)

        get_or_create_wallet(
            db,
            user.id,
        )

        return user, False

    # Step 2: Do not silently link an existing email account.
    existing_email_user = db.scalar(
        select(User).where(User.email == email)
    )

    if existing_email_user is not None:
        raise GoogleAccountConflictError()

    # A deleted account frees its email for a new sign-up, except when it
    # was banned or suspended at the time: deleting must not lift a ban.
    from app.services.account_deletion_service import is_banned_returning_email

    if is_banned_returning_email(db, email):
        raise InactiveUserError()

    # Step 3: Create the new user.
    user = User(
        google_id=google_id,
        email=email,
        name=google_user.get("name"),
        profile_picture=google_user.get(
            "profile_picture"
        ),
        is_active=True,
        is_deletion_requested=False,
        referral_claim_expires_at=(
            datetime.now(timezone.utc)
            + timedelta(
                hours=settings.REFERRAL_CLAIM_WINDOW_HOURS
            )
        ),
    )

    try:
        # SAVEPOINT lets us recover from a concurrent
        # insert without rolling back the outer transaction.
        with db.begin_nested():
            db.add(user)
            db.flush()

    except IntegrityError:

        # Another request may have created this Google user.
        user = _get_google_user(
            db,
            google_id,
        )

        if user is not None:

            _validate_google_user(user)

            get_or_create_wallet(
                db,
                user.id,
            )

            return user, False

        # Another account may now own the email.
        raise GoogleAccountConflictError()

    get_or_create_wallet(
        db,
        user.id,
    )

    return user, True
