"""Referral attribution tests for Google registration."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.routes import auth
from app.core.database import get_db
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import translate, load_translations
from app.main import app


GOOGLE_URL = "/api/v1/auth/google"
VALID_CODE = "AB12345678"

LANGUAGES = ["en", "ml", "hi", "kn", "ta", "te"]


@pytest.fixture
def context(monkeypatch):
    db = MagicMock()

    user = SimpleNamespace(
        id=uuid4(),
        google_id="test-google-user",
        email="referral@example.test",
        name="Referral Test User",
        profile_picture=None,
        is_active=True,
    )

    google_user = {
        "google_id": user.google_id,
        "email": user.email,
        "name": user.name,
        "profile_picture": None,
    }

    verify_service = MagicMock(
        return_value=google_user
    )

    user_service = MagicMock(
        return_value=(user, True)
    )

    claim_service = MagicMock()

    access_service = MagicMock(
        return_value="mock-access-token"
    )

    refresh_service = MagicMock(
        return_value="mock-refresh-token"
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        verify_service,
    )

    monkeypatch.setattr(
        auth,
        "get_or_create_google_user",
        user_service,
    )

    monkeypatch.setattr(
        auth,
        "claim_referral",
        claim_service,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        access_service,
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        refresh_service,
    )

    # The registration bonus runs in its own transaction; tests in
    # test_registration_bonus.py cover it.
    monkeypatch.setattr(auth, "record_signup_attribution", MagicMock())
    monkeypatch.setattr(auth, "process_registration_bonus", MagicMock(return_value=None))

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            google_user=google_user,
            verify_service=verify_service,
            user_service=user_service,
            claim_service=claim_service,
            access_service=access_service,
            refresh_service=refresh_service,
        )

    finally:
        client.close()


def register(context, language="en", **fields):
    return context.client.post(
        GOOGLE_URL,
        json={
            "id_token": "mock-google-token",
            **fields,
        },
        headers={
            "Accept-Language": language,
        },
    )


def assert_successful_authentication(
    context,
    response,
    is_new_user=True,
    language="en",
):
    assert response.status_code == (
        201 if is_new_user else 200
    )

    body = response.json()

    assert body["success"] is True
    assert body["is_new_user"] is is_new_user

    message_key = (
        "auth.registration_success"
        if is_new_user
        else "auth.login_success"
    )

    assert body["message"] == translate(
        message_key,
        language,
    )

    assert body["user"]["id"] == str(
        context.user.id
    )

    assert body["user"]["email"] == (
        context.user.email
    )

    assert body["tokens"] == {
        "access_token": "mock-access-token",
        "refresh_token": "mock-refresh-token",
        "token_type": "bearer",
        "expires_in": (
            auth.JWT_ACCESS_TOKEN_EXPIRE_MINUTES * 60
        ),
    }

    context.verify_service.assert_called_once_with(
        "mock-google-token"
    )

    context.user_service.assert_called_once_with(
        context.db,
        context.google_user,
    )

    context.access_service.assert_called_once_with(
        context.user.id
    )

    context.refresh_service.assert_called_once_with(
        context.db,
        context.user.id,
    )

    context.db.commit.assert_called_once()

    context.db.refresh.assert_called_once_with(
        context.user
    )

    context.db.rollback.assert_not_called()


def assert_registration_rejected(
    context,
    response,
    status_code,
):
    assert response.status_code == status_code

    assert "tokens" not in response.json()

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()


# --------------------------------------------------
# Successful registration and login
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_registration_without_referral(
    context,
    language,
):
    response = register(
        context,
        language=language,
    )

    assert_successful_authentication(
        context,
        response,
        language=language,
    )

    context.claim_service.assert_not_called()


def test_registration_with_null_referral(context):
    response = register(
        context,
        referral_code=None,
    )

    assert_successful_authentication(
        context,
        response,
    )

    context.claim_service.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_registration_with_valid_referral(
    context,
    language,
):
    response = register(
        context,
        language=language,
        referral_code=VALID_CODE,
    )

    assert_successful_authentication(
        context,
        response,
        language=language,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        source="signup",
        ip=None,
    )


@pytest.mark.parametrize(
    "code",
    [
        "ab12345678",
        " AB12345678 ",
        " ab12345678 ",
    ],
)
def test_registration_normalizes_referral_code(
    context,
    code,
):
    response = register(
        context,
        referral_code=code,
    )

    assert_successful_authentication(
        context,
        response,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        source="signup",
        ip=None,
    )


def test_existing_account_login_without_referral(
    context,
):
    context.user_service.return_value = (
        context.user,
        False,
    )

    response = register(context)

    assert_successful_authentication(
        context,
        response,
        is_new_user=False,
    )

    context.claim_service.assert_not_called()


# --------------------------------------------------
# Existing accounts cannot claim at login
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_existing_account_referral_rejected(
    context,
    language,
):
    context.user_service.return_value = (
        context.user,
        False,
    )

    response = register(
        context,
        language=language,
        referral_code=VALID_CODE,
    )

    assert_registration_rejected(
        context,
        response,
        403,
    )

    assert response.json() == {
        "detail": translate(
            "referral.claim_existing_account",
            language,
        )
    }

    context.claim_service.assert_not_called()


def test_client_cannot_override_new_user_status(
    context,
):
    context.user_service.return_value = (
        context.user,
        False,
    )

    response = register(
        context,
        referral_code=VALID_CODE,
        is_new_user=True,
    )

    assert_registration_rejected(
        context,
        response,
        403,
    )

    context.claim_service.assert_not_called()


def test_client_cannot_override_referred_user_id(
    context,
):
    response = register(
        context,
        referral_code=VALID_CODE,
        referred_user_id=str(uuid4()),
    )

    assert_successful_authentication(
        context,
        response,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        source="signup",
        ip=None,
    )


# --------------------------------------------------
# Invalid referral request validation
# --------------------------------------------------


@pytest.mark.parametrize(
    "code",
    [
        "",
        "   ",
        "ABC123",
        "TB8K4M2XP",
        "ABCDEFGHIJK",
        "AB123@5678",
        1234567890,
    ],
)
def test_malformed_registration_referral(
    context,
    code,
):
    response = register(
        context,
        referral_code=code,
    )

    assert response.status_code == 422

    context.verify_service.assert_not_called()
    context.user_service.assert_not_called()
    context.claim_service.assert_not_called()

    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Referral errors and localization
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    ("status_code", "message_key"),
    [
        (404, "referral.claim_invalid_code"),
        (422, "referral.claim_self_referral"),
        (409, "referral.claim_already_claimed"),
        (403, "referral.claim_active_account_required"),
        (403, "referral.claim_window_expired"),
        (403, "referral.claim_after_paid_call"),
    ],
)
def test_referral_registration_error_localization(
    context,
    language,
    status_code,
    message_key,
):
    context.claim_service.side_effect = (
        LocalizedHTTPException(
            status_code,
            message_key,
        )
    )

    response = register(
        context,
        language=language,
        referral_code=VALID_CODE,
    )

    assert_registration_rejected(
        context,
        response,
        status_code,
    )

    translations = load_translations(language)

    assert message_key in translations

    assert response.json() == {
        "detail": translations[message_key],
    }

    assert translations[message_key] == translate(
        message_key,
        language,
    )

    if language != "en":
        assert translations[message_key] != translate(
            message_key,
            "en",
        )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        source="signup",
        ip=None,
    )


# --------------------------------------------------
# Transaction failure handling
# --------------------------------------------------


@pytest.mark.parametrize(
    "with_referral",
    [True, False],
)
@pytest.mark.parametrize(
    "failure_target",
    [
        "user_service",
        "access_service",
        "refresh_service",
        "commit",
    ],
)
def test_registration_failure_rolls_back(
    context,
    with_referral,
    failure_target,
):
    if failure_target == "commit":
        target = context.db.commit
    else:
        target = getattr(context, failure_target)

    target.side_effect = RuntimeError(
        "Sensitive internal registration error"
    )

    fields = {}

    if with_referral:
        fields["referral_code"] = VALID_CODE

    response = register(
        context,
        **fields,
    )

    assert response.status_code == 500

    assert response.json() == {
        "detail": translate(
            "auth.google_auth_failed",
            "en",
        )
    }

    assert "Sensitive internal" not in response.text

    assert "tokens" not in response.json()

    context.db.rollback.assert_called_once()
    context.db.refresh.assert_not_called()

    if failure_target == "commit":
        context.db.commit.assert_called_once()
    else:
        context.db.commit.assert_not_called()

    if with_referral and failure_target != "user_service":
        context.claim_service.assert_called_once_with(
            context.db,
            context.user.id,
            VALID_CODE,
            source="signup",
            ip=None,
        )
    else:
        context.claim_service.assert_not_called()

    if failure_target in {
        "user_service",
        "access_service",
    }:
        context.refresh_service.assert_not_called()


def test_unexpected_claim_failure_rolls_back(context):
    context.claim_service.side_effect = RuntimeError(
        "Unexpected referral database failure"
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_registration_rejected(
        context,
        response,
        500,
    )

    assert response.json() == {
        "detail": translate(
            "auth.google_auth_failed",
            "en",
        )
    }

    context.claim_service.assert_called_once()


# --------------------------------------------------
# Registration operation ordering
# --------------------------------------------------


def test_referral_claim_runs_before_token_creation(
    context,
):
    operations = []

    def create_user(*args, **kwargs):
        operations.append("create_user")
        return context.user, True

    def claim(*args, **kwargs):
        operations.append("claim")

    def create_access(*args, **kwargs):
        operations.append("access_token")
        return "mock-access-token"

    def create_refresh(*args, **kwargs):
        operations.append("refresh_token")
        return "mock-refresh-token"

    context.user_service.side_effect = create_user

    context.claim_service.side_effect = claim

    context.access_service.side_effect = create_access

    context.refresh_service.side_effect = create_refresh

    context.db.commit.side_effect = (
        lambda: operations.append("commit")
    )

    context.db.refresh.side_effect = (
        lambda user: operations.append("refresh_user")
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_successful_authentication(
        context,
        response,
    )

    assert operations == [
        "create_user",
        "claim",
        "access_token",
        "refresh_token",
        "commit",
        "refresh_user",
    ]