
'''Dependencies for account deletion email verification.'''

import logging

from collections.abc import Generator
from urllib.parse import urlsplit, parse_qsl

from redis import Redis

from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException

from app.services.email_service import EmailService

from app.services.account_deletion_otp_store import (
    AccountDeletionOTPStore,
)

from app.services.account_deletion_otp_service import (
    AccountDeletionOTPService,
    DeletionOTPConfigurationError,
    load_otp_secret,
)


logger = logging.getLogger(__name__)


def get_account_deletion_otp_service() -> Generator[
    AccountDeletionOTPService, None, None
]:
    '''Provide a request-scoped OTP verification service.'''

    client = None

    try:
        secret = load_otp_secret(settings)

        url = settings.REDIS_URL

        if not url or not url.strip():
            raise DeletionOTPConfigurationError(
                "Redis configuration missing."
            )

        parsed = urlsplit(url)

        if parsed.scheme not in ("redis", "rediss"):
            raise DeletionOTPConfigurationError(
                "Invalid Redis configuration."
            )

        # URL options must not override security settings.
        if any(
            key != "db"
            for key, _ in parse_qsl(parsed.query)
        ):
            raise DeletionOTPConfigurationError(
                "Unsupported Redis URL options."
            )

        options = {
            "decode_responses": True,
            "socket_connect_timeout": 5,
            "socket_timeout": 5,
        }

        if parsed.scheme == "rediss":
            options["ssl_cert_reqs"] = "required"
            options["ssl_check_hostname"] = True

        elif (
            parsed.hostname not in ("localhost", "127.0.0.1", "::1")
            and not settings.ACCOUNT_DELETION_ALLOW_PLAINTEXT_REDIS
        ):
            raise DeletionOTPConfigurationError(
                "Remote OTP storage requires TLS."
            )

        client = Redis.from_url(url, **options)

        service = AccountDeletionOTPService(
            store=AccountDeletionOTPStore(client),
            secret=secret,
            email_service=EmailService(),
        )

    except Exception as exc:
        # Configuration messages are fixed strings without secrets.
        logger.error(
            "Account deletion OTP service unavailable: %s",
            str(exc) if isinstance(exc, DeletionOTPConfigurationError)
            else type(exc).__name__,
        )
        if client is not None:
            try:
                client.close()
            except Exception:
                pass

        raise LocalizedHTTPException(
            status_code=503,
            message_key="account_deletion.service_unavailable",
        ) from None

    try:
        yield service
    finally:
        try:
            client.close()
        except Exception:
            pass
