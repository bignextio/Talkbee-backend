
'''Account deletion email verification service.'''

import hmac

from datetime import datetime, timezone

from app.models.user import User
from app.services.account_deletion_email_service import render_otp_email
from app.services.email_service import EmailService

from app.services.account_deletion_otp_security import (
    normalize_email,
    generate_otp,
    generate_challenge_id,
    generate_authorization_token,
    build_account_binding,
    hash_otp,
)

from app.services.account_deletion_otp_store import (
    AccountDeletionOTPStore,
    OTPStorageUnavailableError,
)


class DeletionOTPConfigurationError(RuntimeError):
    '''OTP verification is not configured.'''


class DeletionEmailMismatchError(RuntimeError):
    '''Submitted email does not match the registered email.'''


class DeletionOTPAccountNotAllowedError(RuntimeError):
    '''Account is not eligible for deletion verification.'''


def load_otp_secret(config) -> bytes:
    '''Load and validate the dedicated OTP signing secret.'''

    value = config.ACCOUNT_DELETION_OTP_SECRET.get_secret_value()

    if (
        len(value) != 64
        or any(c not in "0123456789abcdef" for c in value)
    ):
        raise DeletionOTPConfigurationError(
            "Account deletion verification is not configured."
        )

    return bytes.fromhex(value)


def ensure_account_eligible(user: User) -> None:
    '''Reject accounts that cannot initiate deletion.'''

    if (
        not user.is_active
        or user.is_deletion_requested
        or user.deleted_at is not None
        or (
            user.suspended_until is not None
            and user.suspended_until > datetime.now(timezone.utc)
        )
    ):
        raise DeletionOTPAccountNotAllowedError(
            "Account is not eligible for deletion verification."
        )


def account_binding(user: User) -> str:
    return build_account_binding(
        user.id,
        user.email,
        user.tokens_invalidated_at,
    )


class AccountDeletionOTPService:
    '''Coordinate secure OTP issuance and verification.'''

    def __init__(
        self,
        *,
        store: AccountDeletionOTPStore,
        secret: bytes,
        email_service: EmailService,
    ):
        if not isinstance(secret, bytes) or len(secret) != 32:
            raise DeletionOTPConfigurationError(
                "Invalid OTP configuration."
            )

        self.store = store
        self.secret = secret
        self.email_service = email_service

    def send_otp(
        self,
        *,
        user: User,
        submitted_email: str,
    ) -> int:
        """Return the remaining challenge lifetime in milliseconds."""
        ensure_account_eligible(user)

        try:
            submitted = normalize_email(submitted_email)
            registered = normalize_email(user.email)

        except ValueError:
            raise DeletionEmailMismatchError(
                "Email address does not match."
            ) from None

        if not hmac.compare_digest(
            submitted.encode("utf-8"),
            registered.encode("utf-8"),
        ):
            raise DeletionEmailMismatchError(
                "Email address does not match."
            )

        binding = account_binding(user)
        challenge_id = generate_challenge_id()
        otp = generate_otp()

        digest = hash_otp(
            secret=self.secret,
            account_binding=binding,
            challenge_id=challenge_id,
            otp=otp,
        )

        self.store.issue(
            user_id=user.id,
            challenge_id=challenge_id,
            binding=binding,
            digest=digest,
        )

        try:
            message = render_otp_email(otp, user.preferred_language)
            self.email_service.send_email(
                recipient=user.email,
                subject=message.subject,
                body=message.body,
                html_body=message.html_body,
                idempotency_key=(
                    "account-deletion-otp/" + challenge_id
                ),
            )

            return self.store.activate(
                user.id,
                challenge_id,
            )

        except Exception:
            try:
                self.store.discard(
                    user.id,
                    challenge_id,
                )
            except OTPStorageUnavailableError:
                # Unconfirmed challenges remain unusable
                # and expire automatically.
                pass

            raise

    def verify_otp(
        self,
        *,
        user: User,
        otp: str,
    ) -> str:
        ensure_account_eligible(user)

        binding = account_binding(user)

        challenge_id = self.store.get_challenge_id(
            user.id
        )

        digest = hash_otp(
            secret=self.secret,
            account_binding=binding,
            challenge_id=challenge_id,
            otp=otp,
        )

        authorization_token = generate_authorization_token()

        self.store.verify(
            user_id=user.id,
            challenge_id=challenge_id,
            binding=binding,
            digest=digest,
            authorization_token=authorization_token,
        )

        return authorization_token

    def consume_authorization(
        self,
        *,
        user: User,
        authorization_token: str,
    ) -> None:
        ensure_account_eligible(user)

        self.store.consume_authorization(
            user_id=user.id,
            binding=account_binding(user),
            authorization_token=authorization_token,
        )
