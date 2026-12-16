from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app.api.routes import account_deletion as routes

from app.core.config import settings
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import translate

from app.core.exception_handlers import (
    localized_http_exception_handler,
    localized_request_validation_handler,
)

from app.services.account_deletion_otp_store import (
    InvalidDeletionOTPError,
    InvalidDeletionAuthorizationError,
    OTPStorageUnavailableError,
)

from app.services.account_deletion_otp_service import (
    AccountDeletionOTPService,
)


BASE = "/api/v1/account"

LANGUAGES = ["en", "ml", "hi", "kn", "ta", "te"]

FAKE_OTP = "012345"
FAKE_TOKEN = "a" * 43
INTERNAL_SECRET = "internal-sensitive-test-value"


@pytest.fixture
def context():
    assert not settings.SMTP_ENABLED
    assert not settings.RESEND_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_ENABLED
    assert not settings.ACCOUNT_DELETION_EMAIL_REMINDERS_ENABLED

    app = FastAPI()

    app.include_router(routes.router)

    app.add_exception_handler(
        LocalizedHTTPException,
        localized_http_exception_handler,
    )

    app.add_exception_handler(
        RequestValidationError,
        localized_request_validation_handler,
    )

    user = SimpleNamespace(
        id=uuid4(),
        email="test@example.com",
    )

    db = Mock()

    otp_service = Mock(
        spec=AccountDeletionOTPService
    )

    app.dependency_overrides[
        routes.get_current_user
    ] = lambda: user

    app.dependency_overrides[
        routes.get_db
    ] = lambda: db

    app.dependency_overrides[
        routes.get_account_deletion_otp_service
    ] = lambda: otp_service

    with TestClient(app) as client:
        yield SimpleNamespace(
            client=client,
            user=user,
            db=db,
            otp_service=otp_service,
        )

    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "payload, sensitive",
    [
        ({}, None),
        ({"otp": "123456789"}, "123456789"),
        ({"otp": "12345"}, "12345"),
        ({"otp": "ABCDEF"}, "ABCDEF"),
        ({"otp": 987654}, "987654"),
        ({"otp": None}, None),
    ],
)
@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_otp_redacted(
    context,
    payload,
    sensitive,
    language,
):
    response = context.client.post(
        BASE + "/verify-deletion-otp",
        json=payload,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 422

    if sensitive is not None:
        assert sensitive not in response.text

    for error in response.json()["detail"]:
        assert "input" not in error
        assert "error" not in error.get("ctx", {})

    context.otp_service.verify_otp.assert_not_called()


@pytest.mark.parametrize(
    "payload, sensitive",
    [
        (
            {"reason": "privacy_concern"},
            None,
        ),
        (
            {
                "reason": "privacy_concern",
                "deletion_authorization_token": "private-short-token",
            },
            "private-short-token",
        ),
        (
            {
                "reason": "privacy_concern",
                "deletion_authorization_token": "z" * 80,
            },
            "z" * 80,
        ),
        (
            {
                "reason": "privacy_concern",
                "deletion_authorization_token": None,
            },
            None,
        ),
    ],
)
@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_authorization_redacted(
    context,
    payload,
    sensitive,
    language,
):
    with patch.object(
        routes,
        "request_account_deletion",
    ) as deletion:

        response = context.client.post(
            BASE + "/delete-request",
            json=payload,
            headers={"Accept-Language": language},
        )

        assert response.status_code == 422

        if sensitive is not None:
            assert sensitive not in response.text

        for error in response.json()["detail"]:
            assert "input" not in error
            assert "error" not in error.get("ctx", {})

        deletion.assert_not_called()

    context.db.commit.assert_not_called()

    context.otp_service.consume_authorization.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_malformed_otp_json_redacted(context, language):
    response = context.client.post(
        BASE + "/verify-deletion-otp",
        content='{"otp":"sensitive-otp-value"',
        headers={
            "Content-Type": "application/json",
            "Accept-Language": language,
        },
    )

    assert response.status_code == 422
    assert "sensitive-otp-value" not in response.text

    context.otp_service.verify_otp.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_malformed_authorization_json_redacted(
    context,
    language,
):
    with patch.object(
        routes,
        "request_account_deletion",
    ) as deletion:

        response = context.client.post(
            BASE + "/delete-request",
            content=(
                '{"reason":"privacy_concern",'
                '"deletion_authorization_token":"'
                + FAKE_TOKEN
                + '"'
            ),
            headers={
                "Content-Type": "application/json",
                "Accept-Language": language,
            },
        )

        assert response.status_code == 422
        assert FAKE_TOKEN not in response.text

        deletion.assert_not_called()

    context.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_otp_localized(context, language):
    context.otp_service.verify_otp.side_effect = (
        InvalidDeletionOTPError(INTERNAL_SECRET)
    )

    response = context.client.post(
        BASE + "/verify-deletion-otp",
        json={"otp": FAKE_OTP},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 400

    assert response.json()["detail"] == translate(
        "account_deletion.otp_invalid",
        language,
    )

    assert FAKE_OTP not in response.text
    assert INTERNAL_SECRET not in response.text


@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_authorization_localized(
    context,
    language,
):
    with patch.object(
        routes,
        "request_account_deletion",
        side_effect=InvalidDeletionAuthorizationError(
            INTERNAL_SECRET
        ),
    ):

        response = context.client.post(
            BASE + "/delete-request",
            json={
                "reason": "privacy_concern",
                "deletion_authorization_token": FAKE_TOKEN,
            },
            headers={"Accept-Language": language},
        )

    assert response.status_code == 400

    assert response.json()["detail"] == translate(
        "account_deletion.otp_authorization_invalid",
        language,
    )

    assert response.headers["Cache-Control"] == "no-store"

    assert FAKE_TOKEN not in response.text
    assert INTERNAL_SECRET not in response.text

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_redis_failure_redacted(context, language):
    context.otp_service.verify_otp.side_effect = (
        OTPStorageUnavailableError(INTERNAL_SECRET)
    )

    response = context.client.post(
        BASE + "/verify-deletion-otp",
        json={"otp": FAKE_OTP},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 503

    assert response.json()["detail"] == translate(
        "account_deletion.service_unavailable",
        language,
    )

    assert INTERNAL_SECRET not in response.text
    assert FAKE_OTP not in response.text


@pytest.mark.parametrize("language", LANGUAGES)
def test_successful_verification_no_store(
    context,
    language,
):
    context.otp_service.verify_otp.return_value = (
        FAKE_TOKEN
    )

    response = context.client.post(
        BASE + "/verify-deletion-otp",
        json={"otp": FAKE_OTP},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert body["message"] == translate(
        "account_deletion.otp_verified",
        language,
    )

    assert (
        body["data"]["deletion_authorization_token"]
        == FAKE_TOKEN
    )

    assert body["data"]["expires_in"] == 300

    assert response.headers["Cache-Control"] == "no-store"

    assert FAKE_OTP not in response.text

    context.otp_service.verify_otp.assert_called_once_with(
        user=context.user,
        otp=FAKE_OTP,
    )

    context.db.commit.assert_not_called()


def test_send_otp_disabled(context):
    response = context.client.post(
        BASE + "/send-deletion-otp",
        json={"email": context.user.email},
    )

    assert response.status_code == 503

    context.otp_service.send_otp.assert_not_called()


@pytest.mark.parametrize(
    "endpoint,payload",
    [
        (
            "/verify-deletion-otp",
            {
                "otp": FAKE_OTP,
                INTERNAL_SECRET: True,
            },
        ),
        (
            "/delete-request",
            {
                "reason": "privacy_concern",
                "deletion_authorization_token": FAKE_TOKEN,
                INTERNAL_SECRET: True,
            },
        ),
    ],
)
def test_unexpected_field_name_redacted(
    context,
    endpoint,
    payload,
):
    response = context.client.post(
        BASE + endpoint,
        json=payload,
    )

    assert response.status_code == 422
    assert INTERNAL_SECRET not in response.text
